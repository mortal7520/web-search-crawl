"""L2 HTTP/2+3 layer (`curl_cffi` session pool with retirement, hardened per-hop Rust `wreq`, RFC 9111 `hishel` cache preserving `final_url`, and raw RFC 9309 `robots.txt` fetcher)."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import dataclasses
import queue
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.fetch.distill import assess_text_quality, distill_response, find_alternate_markdown_url, parse_content_signals, parse_rsc_flight
from wsc.kernel.archive import write_response
from wsc.kernel.cache import cached_http_get
from wsc.kernel.config import decode_http_bytes, run_async
from wsc.kernel.models import Page
from wsc.kernel.net_guard import NetGuardError, scrub_credentials, strip_cross_origin_headers, validate_public_url

_MAX_BYTES = 8 * 1024 * 1024
_IMPERSONATE_PROFILES = ("chrome", "chrome136", "chrome131", "safari")


@dataclasses.dataclass
class _SessionUnit:
    sess: Any
    profile: str
    uses: int = 0
    max_uses: int = 50
    created_at: float = dataclasses.field(default_factory=time.monotonic)
    max_age_sec: float = 900.0
    error_score: int = 0

    def is_usable(self) -> bool:
        return self.uses < self.max_uses and self.error_score < 3 and (time.monotonic() - self.created_at) < self.max_age_sec


class _SessionPool:
    """Crawlee-style HTTP/2 `curl_cffi` SessionPool tracking usage count, max age, error score, and automatic TLS profile rotation."""

    def __init__(self, max_size: int = 16, *, max_uses: int = 50, max_age_sec: float = 900.0) -> None:
        self._pool: queue.LifoQueue[_SessionUnit] = queue.LifoQueue(maxsize=max_size)
        self._sem = threading.Semaphore(max(1, int(max_size)))
        self._lock = threading.Lock()
        self._idx = 0
        self._max_uses = max_uses
        self._max_age_sec = max_age_sec
        self._retired_count = 0

    def _next_profile(self) -> str:
        with self._lock:
            prof = _IMPERSONATE_PROFILES[self._idx % len(_IMPERSONATE_PROFILES)]
            self._idx += 1
            return prof

    def _new_unit(self) -> _SessionUnit:
        from curl_cffi import requests as cr

        prof = self._next_profile()
        try:
            sess = cr.Session(impersonate=prof, use_thread_local_curl=False)
        except Exception:
            prof = "chrome"
            sess = cr.Session(impersonate="chrome", use_thread_local_curl=False)
        return _SessionUnit(sess=sess, profile=prof, max_uses=self._max_uses, max_age_sec=self._max_age_sec)

    def _inc_retired(self) -> None:
        with self._lock:
            self._retired_count += 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"pooled": self._pool.qsize(), "retired": self._retired_count, "created": self._idx}

    @contextlib.contextmanager
    def borrow(self, *, private: bool = False):
        from curl_cffi import CurlOpt, requests as cr

        if private:
            sess = cr.Session(impersonate="chrome", use_thread_local_curl=False)
            try:
                yield sess, (lambda: None)
            finally:
                with contextlib.suppress(Exception):
                    sess.close()
            return

        with self._sem:
            unit: _SessionUnit | None = None
            while True:
                try:
                    cand = self._pool.get_nowait()
                except queue.Empty:
                    break
                if cand.is_usable():
                    unit = cand
                    break
                self._inc_retired()
                with contextlib.suppress(Exception):
                    cand.sess.close()
            if unit is None:
                unit = self._new_unit()
            unit.uses += 1

            def _mark_retire() -> None:
                unit.error_score += 3

            failed = True
            try:
                yield unit.sess, _mark_retire
                failed = False
            finally:
                if failed or not unit.is_usable():
                    self._inc_retired()
                    with contextlib.suppress(Exception):
                        unit.sess.close()
                else:
                    with contextlib.suppress(Exception):
                        unit.sess.cookies.clear()
                        if pinned := getattr(unit.sess, "_wsc_pinned", None):
                            unit.sess._wsc_unpin = list(dict.fromkeys([*(getattr(unit.sess, "_wsc_unpin", None) or []), *pinned]))
                            unit.sess._wsc_pinned = []
                        unit.sess.curl_options.pop(CurlOpt.RESOLVE, None)
                    try:
                        self._pool.put_nowait(unit)
                    except queue.Full:
                        self._inc_retired()
                        with contextlib.suppress(Exception):
                            unit.sess.close()

    def close_all(self) -> None:
        while True:
            try:
                unit = self._pool.get_nowait()
            except queue.Empty:
                break
            with contextlib.suppress(Exception):
                unit.sess.close()


_H2_POOL = _SessionPool()
atexit.register(_H2_POOL.close_all)


def _decode_header_atom(val: Any) -> str:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).decode("latin-1", "replace")
    return str(val)


def _extract_wreq_headers(hdrs_obj: Any) -> dict[str, str]:
    """Extract headers from `wreq` `HeaderMap` (directly iterable yielding `memoryview` pairs, no `.items()`) or dict."""
    out: dict[str, str] = {}
    if hdrs_obj is None:
        return out
    pairs = hdrs_obj.items() if hasattr(hdrs_obj, "items") else hdrs_obj
    with contextlib.suppress(Exception):
        for k, v in pairs:
            out[_decode_header_atom(k).lower()] = _decode_header_atom(v)
    return out


def fetch_wreq(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None,
    proxy: str | None = None,
    private: bool = False,
    prefer_html: bool = False,
) -> Page:
    """Hardened Rust `wreq` HTTP/2+3 fetcher: per-hop SSRF check, real HeaderMap decoding, unified timeout over streaming, trailer safety, and 8 MiB cap."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="http:wreq_rust")
    if proxy:
        p.error = "rejected: wreq direct path does not accept custom proxy; use http/curl_cffi"
        return p
    default_accept = "text/html, application/xhtml+xml;q=0.9, */*;q=0.8" if prefer_html else "text/markdown, text/html;q=0.9, */*;q=0.8"
    base_hdrs = {"Accept": default_accept, **(headers or {})}

    try:
        async def _go() -> tuple[int, str, dict[str, str], bytes]:
            import wreq

            emu = getattr(wreq.Emulation, "Chrome136", getattr(wreq.Emulation, "Chrome131"))
            policy = getattr(getattr(wreq, "redirect", None), "Policy", None)
            if policy is None or not hasattr(policy, "none"):
                raise NetGuardError("wreq redirect.Policy.none unavailable (fail-closed)", state="network_policy_rejected")
            dns_cls = getattr(wreq, "DnsOptions", None)
            if not private and (dns_cls is None or not hasattr(dns_cls, "add_resolve")):
                raise NetGuardError("wreq DnsOptions.add_resolve unavailable (fail-closed)", state="network_policy_rejected")
            cur = url
            seed_origin: tuple[str, str, int] | None = None
            async with asyncio.timeout(max(0.05, float(timeout))):
                for hop in range(7):
                    cur, ips = validate_public_url(cur, allow_private=private)
                    sp = urllib.parse.urlsplit(cur)
                    sch, host = sp.scheme.lower(), (sp.hostname or "").strip("[]").lower()
                    port = sp.port or (443 if sch == "https" else 80)
                    origin = (sch, host, port)
                    if hop == 0 or seed_origin is None:
                        seed_origin = origin
                    hop_hdrs = strip_cross_origin_headers(base_hdrs, origin, seed_origin)
                    client_kw: dict[str, Any] = {"emulation": emu, "redirect": policy.none()}
                    if not private and ips and dns_cls is not None:
                        dns_opts = dns_cls()
                        dns_opts.add_resolve(host, [ips[0]])
                        client_kw["dns_options"] = dns_opts
                    client = wreq.Client(**client_kw)
                    resp = await client.get(cur, headers=hop_hdrs)
                    st = resp.status.as_int() if hasattr(resp.status, "as_int") else int(resp.status)
                    rh = _extract_wreq_headers(getattr(resp, "headers", None))
                    loc = rh.get("location")
                    if 300 <= st < 400 and loc:
                        cur = urllib.parse.urljoin(cur, loc.strip())
                        continue
                    clen = getattr(resp, "content_length", None)
                    if isinstance(clen, int) and clen > _MAX_BYTES:
                        raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                    if hasattr(resp, "stream"):
                        chunks: list[bytes] = []
                        total = 0
                        async for ch in resp.stream():
                            if isinstance(ch, (bytes, bytearray, memoryview)):
                                b = bytes(ch)
                                total += len(b)
                                if total > _MAX_BYTES:
                                    raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                                chunks.append(b)
                            else:
                                # HTTP/2+3 trailer HeaderMap frame: merge metadata without corrupting body bytes
                                rh.update(_extract_wreq_headers(ch))
                        raw = b"".join(chunks)
                    elif hasattr(resp, "bytes"):
                        raw = bytes(await resp.bytes())
                        if len(raw) > _MAX_BYTES:
                            raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                    else:
                        raw = (await resp.text()).encode("utf-8", "replace")
                        if len(raw) > _MAX_BYTES:
                            raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                    final_u = str(getattr(resp, "url", cur) or cur)
                    validate_public_url(final_u, allow_private=private)
                    return st, final_u, rh, raw
                raise NetGuardError("redirect_limit", state="redirect_limit")

        status, final_url, resp_hdrs, raw = run_async(_go())
        ctype = resp_hdrs.get("content-type", "").lower()
        body = decode_http_bytes(raw, ctype, meta=p.meta)
        p.url, p.status = final_url, status
        p.meta.update({"content_type": ctype, "final_url": final_url, "content_signals": parse_content_signals(resp_hdrs)})
        title, md, links, is_edge = distill_response(body, content_type=ctype, base_url=final_url)
        p.title, p.markdown, p.text, p.links = title, md, md, links
        if is_edge:
            p.meta["edge_markdown"] = True
        elif "html" in ctype or not ctype:
            p.html = body
        if status >= 400:
            p.error = f"HTTP {status}"
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return assess_text_quality(p)


def _apply_dns_pin(sess: Any, host: str, port: int, ip: str) -> None:
    """Apply per-hop `CURLOPT_RESOLVE` IP pinning and flush previously retired pins on pooled curl handles."""
    from curl_cffi import CurlOpt

    hp = f"{host}:{port}"
    entries = [f"-{old}" for old in (getattr(sess, "_wsc_unpin", None) or []) if old != hp]
    entries.append(f"{hp}:[{ip}]" if ":" in ip else f"{hp}:{ip}")
    sess._wsc_unpin = []
    sess._wsc_pinned = [*(getattr(sess, "_wsc_pinned", None) or []), hp]
    sess.curl_options[CurlOpt.RESOLVE] = entries


def fetch_robots_raw(url: str, *, proxy: str | None = None, timeout: float = 6.0) -> str | None:
    """Fetch raw UTF-8 `/robots.txt` strictly per RFC 9309 status & streaming 512 KiB rules (returns None on unreachable/5xx)."""
    _MAX_ROBOTS = 512 * 1024
    try:
        cur, ips = validate_public_url(url, allow_private=False)
        proxies = {"http": proxy, "https": proxy} if proxy else None
        with _H2_POOL.borrow(private=False) as (sess, _):
            for _ in range(5):
                cur, ips = validate_public_url(cur, allow_private=False)
                sp = urllib.parse.urlsplit(cur)
                sch, host = sp.scheme.lower(), (sp.hostname or "").strip("[]").lower()
                port = sp.port or (443 if sch == "https" else 80)
                if not proxies and ips:
                    _apply_dns_pin(sess, host, port, ips[0])
                r = sess.get(cur, headers={"Accept": "text/plain, */*;q=0.5"}, timeout=timeout, proxies=proxies, allow_redirects=False, stream=True)
                try:
                    st = int(r.status_code)
                    loc = {str(k).lower(): str(v) for k, v in (r.headers or {}).items()}.get("location")
                    if 300 <= st < 400 and loc:
                        cur = urllib.parse.urljoin(cur, loc.strip())
                        continue
                    if 200 <= st < 300:
                        chunks: list[bytes] = []
                        total = 0
                        for ch in r.iter_content():
                            if not ch:
                                continue
                            remaining = _MAX_ROBOTS - total
                            if remaining <= 0:
                                break
                            chunks.append(ch[:remaining])
                            total += min(len(ch), remaining)
                            if total >= _MAX_ROBOTS:
                                break
                        return b"".join(chunks).decode("utf-8", errors="replace")
                    if st >= 500:
                        return None
                    return ""
                finally:
                    r.close()
    except Exception:
        return None
    return None


def fetch_http(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
    use_cache: bool = True,
    record_warc: Path | None = None,
    follow_alt_md: bool = True,
    use_gpu_clean: bool = False,
    probe_rsc: bool = True,
    prefer_html: bool = False,
    exact_url: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="http")
    default_accept = "text/html, application/xhtml+xml;q=0.9, */*;q=0.8" if prefer_html else "text/markdown, text/html;q=0.9, */*;q=0.8"
    base_hdrs = {"Accept": default_accept, **(headers or {})}
    if exact_url:
        # A cached response may already have followed a redirect.
        use_cache = follow_alt_md = probe_rsc = False
    if prefer_html:
        follow_alt_md = False
    final_holder = [url]

    def _raw_h2_send(req_hdrs: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        from curl_cffi import CurlOpt

        cur, seed_origin = url, None
        proxies = {"http": proxy, "https": proxy} if proxy else None
        with _H2_POOL.borrow(private=private) as (sess, mark_retire):
            for hop in range(7):
                cur, ips = validate_public_url(cur, allow_private=private)
                sp = urllib.parse.urlsplit(cur)
                sch, host = sp.scheme.lower(), (sp.hostname or "").strip("[]").lower()
                port = sp.port or (443 if sch == "https" else 80)
                origin = (sch, host, port)
                if hop == 0 or seed_origin is None:
                    seed_origin = origin
                hop_hdrs = strip_cross_origin_headers(req_hdrs, origin, seed_origin)
                if not proxies and ips:
                    _apply_dns_pin(sess, host, port, ips[0])
                r = sess.get(cur, headers=hop_hdrs, timeout=timeout, proxies=proxies, allow_redirects=False, stream=True)
                status = int(r.status_code)
                resp_hdrs = {str(k).lower(): str(v) for k, v in (r.headers or {}).items()}
                if status in (403, 429, 503):
                    mark_retire()
                if status == 304:
                    r.close()
                    final_holder[0] = cur
                    resp_hdrs["x-wsc-final-url"] = cur
                    return 304, resp_hdrs, b""
                loc = resp_hdrs.get("location")
                if 300 <= status < 400 and loc:
                    r.close()
                    if exact_url:
                        raise NetGuardError("source_redirect")
                    cur = urllib.parse.urljoin(cur, loc.strip())
                    continue
                chunks, total = [], 0
                try:
                    for ch in r.iter_content():
                        if ch:
                            total += len(ch)
                            if total > _MAX_BYTES:
                                raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                            chunks.append(ch)
                finally:
                    r.close()
                final_holder[0] = cur
                resp_hdrs["x-wsc-final-url"] = cur
                return status, resp_hdrs, b"".join(chunks)
            raise NetGuardError("redirect_limit", state="redirect_limit")

    try:
        url, _ = validate_public_url(url, allow_private=private, resolve_dns=False)
        cache_info: dict[str, Any] = {}
        effective_cache = use_cache and not private and record_warc is None
        if effective_cache:
            status, resp_hdrs, raw, cache_info = cached_http_get(url, headers=base_hdrs, send_raw=_raw_h2_send)
        else:
            status, resp_hdrs, raw = _raw_h2_send(base_hdrs)
        cur = str(resp_hdrs.get("x-wsc-final-url") or final_holder[0] or url)
        ctype = resp_hdrs.get("content-type", "").lower()
        sig = parse_content_signals(resp_hdrs)
        body = decode_http_bytes(raw, ctype, meta=p.meta)
        p.url = cur
        p.status = status
        p.engine = "http:hishel_cache" if cache_info.get("cache_hit") else "http:curl_cffi_h2"
        p.meta.update({
            "content_type": ctype,
            "final_url": cur,
            "etag": resp_hdrs.get("etag", ""),
            "last_modified": resp_hdrs.get("last-modified", ""),
            "content_signals": sig,
            **cache_info,
        })
        if "x-markdown-tokens" in resp_hdrs:
            p.meta["x_markdown_tokens"] = resp_hdrs["x-markdown-tokens"]
        if status == 304:
            p.meta["not_modified_304"] = True
            p.elapsed_ms = (time.perf_counter() - t0) * 1000
            return p

        title, md, links, is_edge = distill_response(body, content_type=ctype, base_url=cur, use_gpu_clean=use_gpu_clean)
        if not is_edge and follow_alt_md and status == 200 and (alt_url := find_alternate_markdown_url(resp_hdrs.get("link", ""), cur)):
            sp_orig = urllib.parse.urlsplit(url)
            sp_alt = urllib.parse.urlsplit(alt_url)
            orig_origin = (sp_orig.scheme.lower(), (sp_orig.hostname or "").strip("[]").lower(), sp_orig.port or (443 if sp_orig.scheme.lower() == "https" else 80))
            alt_origin = (sp_alt.scheme.lower(), (sp_alt.hostname or "").strip("[]").lower(), sp_alt.port or (443 if sp_alt.scheme.lower() == "https" else 80))
            alt_hdrs = strip_cross_origin_headers(headers, alt_origin, orig_origin) if headers else None
            alt = fetch_http(
                alt_url,
                timeout=min(timeout, 12.0),
                headers=alt_hdrs,
                proxy=proxy,
                private=private,
                use_cache=use_cache,
                record_warc=record_warc,
                follow_alt_md=False,
                probe_rsc=False,
            )
            if alt.ok() and alt.meta.get("edge_markdown"):
                alt.meta["alternate_markdown_from"] = cur
                return alt
        is_html_resp = ("html" in ctype) or (not ctype)
        if probe_rsc and is_html_resp and not is_edge and status == 200 and len(md) < 180 and (sig.get("vary_rsc") or "__next_f" in body):
            sp_orig = urllib.parse.urlsplit(url)
            sp_cur = urllib.parse.urlsplit(cur)
            orig_origin = (sp_orig.scheme.lower(), (sp_orig.hostname or "").strip("[]").lower(), sp_orig.port or (443 if sp_orig.scheme.lower() == "https" else 80))
            cur_origin = (sp_cur.scheme.lower(), (sp_cur.hostname or "").strip("[]").lower(), sp_cur.port or (443 if sp_cur.scheme.lower() == "https" else 80))
            rsc_hdrs = strip_cross_origin_headers(headers, cur_origin, orig_origin) if headers else None
            rsc = fetch_rsc_flight(cur, timeout=min(timeout, 10.0), headers=rsc_hdrs, proxy=proxy, private=private, record_warc=record_warc)
            if rsc.ok() and len(rsc.markdown) > len(md):
                rsc.meta["rsc_from_url"] = cur
                return rsc
        p.title, p.markdown, p.text, p.links = title, md, md, links
        if is_edge:
            p.meta["edge_markdown"] = True
        elif "html" in ctype or not ctype:
            p.html = body
        if record_warc is not None:
            if not sig.get("allow_cache", True):
                p.meta["warc_recorded"] = False
                p.meta["warc_skipped_policy"] = True
            else:
                try:
                    written = write_response(record_warc, url=cur, status=status, body=raw, headers=resp_hdrs)
                    p.meta["warc_recorded"] = written is not None
                    if written is None:
                        p.meta["warc_error"] = "warc_io module disabled"
                        if not p.error:
                            p.error = "warc_write_failed: warc_io module disabled"
                except Exception as wexc:
                    p.meta["warc_recorded"] = False
                    p.meta["warc_error"] = scrub_credentials(f"{type(wexc).__name__}: {wexc}")
                    if not p.error:
                        p.error = scrub_credentials(f"warc_write_failed: {type(wexc).__name__}: {wexc}")
        if status >= 400 and not p.error:
            p.error = f"HTTP {status}"
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        if not proxy and not exact_url:
            fb = fetch_wreq(url, timeout=timeout, headers=base_hdrs, private=private)
            if fb.ok():
                return fb
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return assess_text_quality(p)


def fetch_rsc_flight(
    url: str,
    *,
    timeout: float = 12.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
    record_warc: Path | None = None,
) -> Page:
    """Probe Next.js App Router React Server Components Flight payload over pure HTTP (`RSC: 1`, 0 browser)."""
    rsc_headers = {
        **(headers or {}),
        "RSC": "1",
        "Next-Router-State-Tree": "%5B%22%22%2C%7B%7D%5D",
        "Accept": "text/x-component, text/plain;q=0.8, */*;q=0.5",
    }
    pg = fetch_http(
        url,
        timeout=timeout,
        headers=rsc_headers,
        proxy=proxy,
        private=private,
        use_cache=False,
        record_warc=record_warc,
        follow_alt_md=False,
        probe_rsc=False,
    )
    ctype = str(pg.meta.get("content_type") or "").lower()
    raw_flight = pg.markdown or pg.html
    if pg.ok() and ("x-component" in ctype or re.search(r"(?m)^[0-9a-f]+:(?:T[0-9a-f]+,|[\[{])", raw_flight)):
        parsed = parse_rsc_flight(raw_flight)
        if parsed:
            pg.engine = "http:rsc_flight"
            pg.markdown = parsed
            pg.text = parsed
            pg.meta["rsc_flight"] = True
            return pg
    pg.error = pg.error or "rsc_flight_unavailable"
    return pg


_MD_LINK_RE = re.compile(r"\[([^\]]{1,160})\]\(([^)\s]+)\)")


def _same_origin(url: str, expected_scheme: str, expected_netloc: str) -> bool:
    sp = urllib.parse.urlsplit(url)
    return sp.scheme.lower() == expected_scheme.lower() and sp.netloc.lower() == expected_netloc.lower()


def _is_valid_llms_doc(page: Page, *, min_chars: int, scheme: str, netloc: str) -> bool:
    if not page.ok() or not _same_origin(page.url, scheme, netloc):
        return False
    if page.html:
        return False
    ctype = str(page.meta.get("content_type") or "").split(";", 1)[0].strip().lower()
    if "html" in ctype:
        return False
    if ctype and ctype not in ("text/plain", "text/markdown", "application/octet-stream") and not page.meta.get("edge_markdown"):
        return False
    return len((page.markdown or "").strip()) >= min_chars


def discover_llms_txt(
    domain_or_url: str,
    *,
    max_shards: int = 8,
    timeout: float = 8.0,
    proxy: str | None = None,
    private: bool = False,
) -> dict[str, Any]:
    """Protocol-first `/llms.txt` + `/llms-full.txt` + same-origin `/_llms/*` & `.md`/`.txt` shard discovery over pure HTTP."""
    raw = (domain_or_url or "").strip()
    probe_url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
    try:
        clean_url, _ = validate_public_url(probe_url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "links": [], "shards": []}

    sp = urllib.parse.urlsplit(clean_url)
    origin = f"{sp.scheme}://{sp.netloc}"
    cache_ok = not private
    llms_page = fetch_http(f"{origin}/llms.txt", timeout=timeout, proxy=proxy, private=private, use_cache=cache_ok, follow_alt_md=False, probe_rsc=False)
    full_page = fetch_http(f"{origin}/llms-full.txt", timeout=timeout, proxy=proxy, private=private, use_cache=cache_ok, follow_alt_md=False, probe_rsc=False)

    llms_text = llms_page.markdown if _is_valid_llms_doc(llms_page, min_chars=20, scheme=sp.scheme, netloc=sp.netloc) else ""
    full_text = full_page.markdown if _is_valid_llms_doc(full_page, min_chars=40, scheme=sp.scheme, netloc=sp.netloc) else ""

    links: list[dict[str, str]] = []
    seen: set[str] = set()
    link_base = llms_page.url or f"{origin}/llms.txt"
    for title, href in _MD_LINK_RE.findall(llms_text):
        ab = urllib.parse.urljoin(link_base, href.strip())
        if not _same_origin(ab, sp.scheme, sp.netloc):
            continue
        try:
            safe_u, _ = validate_public_url(ab, allow_private=private, resolve_dns=False)
        except NetGuardError:
            continue
        if safe_u not in seen:
            seen.add(safe_u)
            links.append({"title": title.strip(), "url": safe_u})

    shard_cands: list[tuple[str, str]] = []
    seen_shards: set[str] = set()
    for item in links:
        defragged, _ = urllib.parse.urldefrag(item["url"])
        spath = urllib.parse.urlsplit(defragged).path.lower()
        if "/_llms/" in spath or spath.endswith((".md", ".txt", ".mdx")):
            if defragged not in seen_shards:
                seen_shards.add(defragged)
                shard_cands.append((item["title"], defragged))
                if len(shard_cands) >= max(0, int(max_shards)):
                    break
    shards: list[dict[str, Any]] = []
    for title, shard_url in shard_cands:
        spg = fetch_http(shard_url, timeout=timeout, proxy=proxy, private=private, use_cache=cache_ok, follow_alt_md=False, probe_rsc=False)
        if _is_valid_llms_doc(spg, min_chars=1, scheme=sp.scheme, netloc=sp.netloc):
            shards.append({
                "title": title,
                "url": spg.url,
                "chars": len(spg.markdown),
                "preview": spg.markdown[:600],
            })

    return {
        "ok": bool(llms_text or full_text),
        "origin": origin,
        "llms_txt_found": bool(llms_text),
        "llms_full_found": bool(full_text),
        "llms_txt_chars": len(llms_text),
        "llms_full_chars": len(full_text),
        "llms_txt_preview": llms_text[:2000],
        "links_count": len(links),
        "links": links[:200],
        "shards": shards,
    }
