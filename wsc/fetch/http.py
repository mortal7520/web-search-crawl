"""L2 HTTP/2+3 layer (`curl_cffi` session pool with retirement, hardened per-hop Rust `wreq`, RFC 9111 `hishel` cache preserving `final_url`, and raw RFC 9309 `robots.txt` fetcher)."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import queue
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.fetch.distill import distill_response, find_alternate_markdown_url, parse_content_signals
from wsc.kernel.archive import write_response
from wsc.kernel.cache import cached_http_get
from wsc.kernel.config import run_async
from wsc.kernel.models import Page
from wsc.kernel.net_guard import NetGuardError, scrub_credentials, strip_cross_origin_headers, validate_public_url

_MAX_BYTES = 8 * 1024 * 1024
_IMPERSONATE_PROFILES = ("chrome", "chrome136", "chrome131", "safari")


class _SessionPool:
    """HTTP/2 `curl_cffi` session pool with automatic retirement on 403/429/503 and TLS profile rotation."""

    def __init__(self, max_size: int = 16) -> None:
        self._pool: queue.LifoQueue[tuple[Any, str]] = queue.LifoQueue(maxsize=max_size)
        self._lock = threading.Lock()
        self._idx = 0

    def _next_profile(self) -> str:
        with self._lock:
            prof = _IMPERSONATE_PROFILES[self._idx % len(_IMPERSONATE_PROFILES)]
            self._idx += 1
            return prof

    @contextlib.contextmanager
    def borrow(self, *, private: bool = False):
        from curl_cffi import CurlOpt, requests as cr

        retire_flag = [False]

        def _mark_retire() -> None:
            retire_flag[0] = True

        if private:
            sess = cr.Session(impersonate="chrome", use_thread_local_curl=False)
            try:
                yield sess, _mark_retire
            finally:
                with contextlib.suppress(Exception):
                    sess.close()
            return

        try:
            sess, prof = self._pool.get_nowait()
        except queue.Empty:
            prof = self._next_profile()
            try:
                sess = cr.Session(impersonate=prof, use_thread_local_curl=False)
            except Exception:
                prof = "chrome"
                sess = cr.Session(impersonate="chrome", use_thread_local_curl=False)
        try:
            yield sess, _mark_retire
        except Exception:
            with contextlib.suppress(Exception):
                sess.close()
            raise
        else:
            if retire_flag[0]:
                with contextlib.suppress(Exception):
                    sess.close()
                return
            with contextlib.suppress(Exception):
                sess.cookies.clear()
                if pinned := getattr(sess, "_wsc_pinned", None):
                    sess._wsc_unpin = list(dict.fromkeys([*(getattr(sess, "_wsc_unpin", None) or []), *pinned]))
                    sess._wsc_pinned = []
                sess.curl_options.pop(CurlOpt.RESOLVE, None)
            try:
                self._pool.put_nowait((sess, prof))
            except queue.Full:
                with contextlib.suppress(Exception):
                    sess.close()

    def close_all(self) -> None:
        while True:
            try:
                s, _ = self._pool.get_nowait()
            except queue.Empty:
                break
            with contextlib.suppress(Exception):
                s.close()


_H2_POOL = _SessionPool()
atexit.register(_H2_POOL.close_all)


def fetch_wreq(url: str, *, timeout: float, headers: dict[str, str] | None, proxy: str | None = None, private: bool = False) -> Page:
    """Hardened Rust `wreq` HTTP/2+3 fetcher: manual per-hop redirect SSRF check, header stripping, timeout, and 8 MiB cap."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="http:wreq_rust")
    if proxy:
        p.error = "rejected: wreq direct path does not accept custom proxy; use http/curl_cffi"
        return p
    base_hdrs = {"Accept": "text/markdown, text/html;q=0.9, */*;q=0.8", **(headers or {})}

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
                resp = await asyncio.wait_for(client.get(cur, headers=hop_hdrs), timeout=timeout)
                st = resp.status.as_int() if hasattr(resp.status, "as_int") else int(resp.status)
                rh: dict[str, str] = {}
                with contextlib.suppress(Exception):
                    for k, v in resp.headers.items():
                        rh[str(k).lower()] = v.decode("latin-1", "replace") if isinstance(v, (bytes, bytearray)) else str(v)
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
                        b = bytes(ch)
                        total += len(b)
                        if total > _MAX_BYTES:
                            raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                        chunks.append(b)
                    raw = b"".join(chunks)
                elif hasattr(resp, "bytes"):
                    raw = bytes(await asyncio.wait_for(resp.bytes(), timeout=timeout))
                    if len(raw) > _MAX_BYTES:
                        raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                else:
                    raw = (await asyncio.wait_for(resp.text(), timeout=timeout)).encode("utf-8", "replace")
                    if len(raw) > _MAX_BYTES:
                        raise NetGuardError("Response exceeded 8 MiB limit", state="body_limit")
                final_u = str(getattr(resp, "url", cur) or cur)
                validate_public_url(final_u, allow_private=private)
                return st, final_u, rh, raw
            raise NetGuardError("redirect_limit", state="redirect_limit")

        status, final_url, resp_hdrs, raw = run_async(_go())
        ctype = resp_hdrs.get("content-type", "").lower()
        body = raw.decode("utf-8", errors="replace")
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
    return p


def fetch_robots_raw(url: str, *, proxy: str | None = None, timeout: float = 6.0) -> str | None:
    """Fetch raw UTF-8 `/robots.txt` strictly per RFC 9309 status & streaming 512 KiB rules (returns None on unreachable/5xx)."""
    from curl_cffi import CurlOpt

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
                    hp = f"{host}:{port}"
                    sess.curl_options[CurlOpt.RESOLVE] = [f"{hp}:[{ips[0]}]" if ":" in ips[0] else f"{hp}:{ips[0]}"]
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
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="http")
    base_hdrs = {"Accept": "text/markdown, text/html;q=0.9, */*;q=0.8", **(headers or {})}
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
                    hp = f"{host}:{port}"
                    entries = [f"-{old}" for old in (getattr(sess, "_wsc_unpin", None) or []) if old != hp]
                    entries.append(f"{hp}:[{ips[0]}]" if ":" in ips[0] else f"{hp}:{ips[0]}")
                    sess._wsc_unpin = []
                    sess._wsc_pinned = [*(getattr(sess, "_wsc_pinned", None) or []), hp]
                    sess.curl_options[CurlOpt.RESOLVE] = entries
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
        cache_info: dict[str, Any] = {}
        if use_cache and record_warc is None:
            status, resp_hdrs, raw, cache_info = cached_http_get(url, headers=base_hdrs, send_raw=_raw_h2_send)
        else:
            status, resp_hdrs, raw = _raw_h2_send(base_hdrs)
        cur = str(resp_hdrs.get("x-wsc-final-url") or final_holder[0] or url)
        ctype = resp_hdrs.get("content-type", "").lower()
        sig = parse_content_signals(resp_hdrs)
        body = raw.decode("utf-8", errors="replace")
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
            alt = fetch_http(alt_url, timeout=min(timeout, 12.0), headers=alt_hdrs, proxy=proxy, private=private, use_cache=use_cache, follow_alt_md=False)
            if alt.ok() and alt.meta.get("edge_markdown"):
                alt.meta["alternate_markdown_from"] = cur
                return alt
        p.title, p.markdown, p.text, p.links = title, md, md, links
        if is_edge:
            p.meta["edge_markdown"] = True
        elif "html" in ctype or not ctype:
            p.html = body
        if record_warc is not None and sig.get("allow_cache", True):
            with contextlib.suppress(Exception):
                write_response(record_warc, url=cur, status=status, body=raw, headers=resp_hdrs)
        if status >= 400:
            p.error = f"HTTP {status}"
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        if not proxy:
            fb = fetch_wreq(url, timeout=timeout, headers=base_hdrs, private=private)
            if fb.ok():
                return fb
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p
