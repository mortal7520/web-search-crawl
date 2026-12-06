"""HTTP TLS-impersonating engine (curl_cffi) with per-hop SSRF guard and backoff retries."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import random
import time
import urllib.parse
from email.utils import parsedate_to_datetime

from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from wsc.contracts import parse_content_signals_headers
from ..models import Page, UA_DEFAULT, html_title, looks_challenged, looks_js_only, to_markdown, to_markdown_with_links

RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
MAX_BODY_BYTES = 8 * 1024 * 1024
_SENSITIVE_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization", "x-api-key", "x-auth-token"})
_ALT_CLIENTS: dict[tuple[str, str, int], object] = {}


def _origin_of(u: str) -> tuple[str, str, int] | None:
    try:
        parsed = urllib.parse.urlsplit(str(u or "").strip())
        sch = parsed.scheme.lower()
        hst = (parsed.hostname or "").strip("[]").lower()
        if not sch or not hst:
            return None
        prt = parsed.port if parsed.port is not None else (443 if sch == "https" else 80)
        return (sch, hst, prt)
    except ValueError:
        return None


def redact_headers_for_redirect(headers: dict[str, str], from_url: str, to_url: str) -> dict[str, str]:
    """Return a copy of `headers`, stripping credentials whenever scheme, host, or port changes."""
    orig_from = _origin_of(from_url)
    orig_to = _origin_of(to_url)
    if orig_from is not None and orig_from == orig_to:
        return dict(headers)
    return {k: v for k, v in headers.items() if str(k).lower() not in _SENSITIVE_HEADERS}


def _capsule_mod(cid: str):
    with contextlib.suppress(Exception):
        from wsc.registry import get_registry

        return get_registry().get_capsule_module(cid)
    return None


def _status_int(raw_status) -> int:
    if isinstance(raw_status, int):
        return raw_status
    if hasattr(raw_status, "as_int"):
        return int(raw_status.as_int())
    return int(str(raw_status).split()[0])


def _header_get(headers_obj, name: str) -> str:
    if headers_obj is None:
        return ""
    if hasattr(headers_obj, "get"):
        val = headers_obj.get(name) or headers_obj.get(name.lower())
        if isinstance(val, (bytes, bytearray)):
            return val.decode("latin1", errors="replace")
        return str(val or "")
    return ""


def _parse_retry_after(raw: str) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    with contextlib.suppress(ValueError):
        return round(max(0.5, min(300.0, float(s))), 3)
    with contextlib.suppress(Exception):
        target = parsedate_to_datetime(s)
        if target.tzinfo is None:
            target = target.replace(tzinfo=dt.timezone.utc)
        delta = (target - dt.datetime.now(dt.timezone.utc)).total_seconds()
        if delta > 0:
            return round(max(0.5, min(300.0, delta)), 3)
    return None


def _try_alt_tls(
    url: str,
    *,
    backend: str,
    headers: dict[str, str],
    timeout: int,
    proxy: str | None,
    private: bool,
    max_bytes: int,
    query: str | None = None,
) -> Page | None:
    """Attempt pooled primp (Chrome 157), wreq (BoringSSL Chrome154), or impit TLS impersonation with per-hop SSRF validation."""
    backends = [backend] if backend in {"primp", "wreq", "impit"} else ["primp", "wreq", "impit"]
    t0 = time.time()
    ic_mod = _capsule_mod("identity_coherence")
    for bk in backends:
        cur = url
        seed_origin = None
        bk_hdrs = dict(headers)
        if ic_mod is not None and bk in ("primp", "wreq"):
            tls_maj = 157 if bk == "primp" else 154
            coh = ic_mod.coherent_chrome_headers(tls_maj)
            bk_hdrs["User-Agent"] = coh["User-Agent"]
            bk_hdrs["Sec-CH-UA"] = coh["Sec-CH-UA"]
        try:
            cacheable_proxy = not (proxy and "@" in proxy)
            ckey = (bk, str(proxy or ""), int(timeout))
            client = _ALT_CLIENTS.get(ckey) if cacheable_proxy else None
            if client is None:
                if bk == "primp":
                    import primp

                    pkw: dict = {"impersonate": "chrome_157", "follow_redirects": False, "timeout": float(timeout)}
                    if proxy:
                        pkw["proxy"] = proxy
                    try:
                        client = primp.Client(**pkw)
                    except Exception:
                        pkw["impersonate"] = "chrome"
                        client = primp.Client(**pkw)
                elif bk == "wreq":
                    import wreq

                    ckw: dict = {"redirect": wreq.redirect.Policy.none(), "emulation": wreq.Emulation.Chrome154}
                    if proxy:
                        ckw["proxies"] = [wreq.Proxy.all(proxy)]
                    client = wreq.blocking.Client(**ckw)
                else:
                    import impit

                    ckw = {
                        "browser": "chrome",
                        "follow_redirects": False,
                        "timeout": float(timeout),
                    }
                    if proxy:
                        ckw["proxy"] = proxy
                    client = impit.Client(**ckw)
                if cacheable_proxy:
                    if len(_ALT_CLIENTS) >= 8:
                        old_k = next(iter(_ALT_CLIENTS))
                        old_c = _ALT_CLIENTS.pop(old_k, None)
                        if old_c is not None and hasattr(old_c, "close"):
                            with contextlib.suppress(Exception):
                                old_c.close()
                    _ALT_CLIENTS[ckey] = client

            hop_hdrs = dict(bk_hdrs)
            prev_url: str | None = None
            for hop in range(7):
                cur, ips = validate_public_url(cur, allow_private=private)
                if prev_url is not None:
                    hop_hdrs = redact_headers_for_redirect(hop_hdrs, prev_url, cur)
                prev_url = cur

                if bk == "wreq":
                    r = client.get(cur, headers=hop_hdrs, timeout=dt.timedelta(seconds=float(timeout)))
                    status = _status_int(r.status)
                    loc = _header_get(r.headers, "location")
                    if 300 <= status < 400 and loc:
                        cur = urllib.parse.urljoin(cur, loc.strip())
                        continue
                    raw_bytes = bytes(r.bytes())
                    ctype = _header_get(r.headers, "content-type")
                    etag_val = _header_get(r.headers, "etag").strip()
                    lm_val = _header_get(r.headers, "last-modified").strip()
                    ra_val = _parse_retry_after(_header_get(r.headers, "retry-after"))
                elif bk == "primp":
                    r = client.get(cur, headers=hop_hdrs)
                    status = int(r.status_code)
                    loc = _header_get(r.headers, "location")
                    if 300 <= status < 400 and loc:
                        cur = urllib.parse.urljoin(cur, loc.strip())
                        continue
                    raw_bytes = bytes(r.content or b"")
                    ctype = _header_get(r.headers, "content-type")
                    etag_val = _header_get(r.headers, "etag").strip()
                    lm_val = _header_get(r.headers, "last-modified").strip()
                    ra_val = _parse_retry_after(_header_get(r.headers, "retry-after"))
                else:
                    r = client.get(cur, headers=hop_hdrs, timeout=float(timeout), follow_redirects=False)
                    status = int(r.status_code)
                    loc = _header_get(r.headers, "location")
                    if 300 <= status < 400 and loc:
                        cur = urllib.parse.urljoin(cur, loc.strip())
                        continue
                    raw_bytes = bytes(r.content or b"")
                    ctype = _header_get(r.headers, "content-type")
                    etag_val = _header_get(r.headers, "etag").strip()
                    lm_val = _header_get(r.headers, "last-modified").strip()
                    ra_val = _parse_retry_after(_header_get(r.headers, "retry-after"))

                if len(raw_bytes) > max_bytes:
                    raise NetGuardError(f"Response body exceeded {max_bytes // (1024 * 1024)} MiB budget", state="body_limit")

                body = raw_bytes.decode("utf-8", errors="replace")
                out = Page(url=url, status=status, engine=f"http:{bk}")
                if "text/markdown" in ctype.lower() or "text/x-markdown" in ctype.lower():
                    out.markdown = out.text = body.strip()
                elif "json" in ctype.lower():
                    out.markdown = "```json\n" + body[:200000] + "\n```"
                    out.text = body
                else:
                    out.html = body
                    out.title = html_title(body)
                    out.markdown, out.text, out.links = to_markdown_with_links(body, cur, query=query)
                out.meta["content_type"] = ctype
                out.meta["final_url"] = cur
                out.meta["resolved_ips"] = ips
                out.meta["tls_backend"] = bk
                if etag_val:
                    out.meta["etag"] = etag_val
                if lm_val:
                    out.meta["last_modified"] = lm_val
                if ra_val is not None:
                    out.meta["retry_after"] = ra_val
                if status >= 400:
                    out.error = f"HTTP {status}"
                out.elapsed = time.time() - t0
                if out.ok() and not looks_challenged(out.status, out.html, out.text):
                    return out
                if backend in {"wreq", "impit"}:
                    return out
                break
        except NetGuardError as exc:
            err_p = Page(url=url, status=0, engine=f"http:{bk}", error=scrub_credentials(f"{exc.state}: {exc.reason}"))
            err_p.elapsed = time.time() - t0
            return err_p
        except Exception:
            if backend == bk:
                return None
            continue
    return None


def _read_bounded_response(r, max_bytes: int = MAX_BODY_BYTES) -> bytes:
    if hasattr(r, "iter_content"):
        chunks: list[bytes] = []
        total = 0
        is_curl_cffi = "curl_cffi" in type(r).__module__
        try:
            it = r.iter_content() if is_curl_cffi else r.iter_content(chunk_size=65536)
            for ch in it:
                if not ch:
                    continue
                total += len(ch)
                if total > max_bytes:
                    raise NetGuardError(
                        f"Response body exceeded {max_bytes // (1024 * 1024)} MiB budget",
                        state="body_limit",
                    )
                chunks.append(ch)
        finally:
            with contextlib.suppress(Exception):
                r.close()
        return b"".join(chunks)
    raw = getattr(r, "content", None)
    if raw is None:
        raw = str(getattr(r, "text", "") or "").encode("utf-8", "replace")
    if len(raw) > max_bytes:
        raise NetGuardError(
            f"Response body exceeded {max_bytes // (1024 * 1024)} MiB budget",
            state="body_limit",
        )
    return raw


def run(
    url: str,
    *,
    timeout: int = 60,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
    cookies: str | None = None,
    private: bool = False,
    max_retries: int = 2,
    max_bytes: int = MAX_BODY_BYTES,
    use_cache: bool = True,
    query: str | None = None,
    tls_backend: str = "auto",
    **_kw,
) -> Page:
    t0 = time.time()
    p = Page(url=url, engine="http")
    has_auth = bool(cookies) or any(str(k).lower() in _SENSITIVE_HEADERS for k in (headers or {}))
    allow_cache = bool(use_cache) and not has_auth

    try:
        validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.status = 0
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    cond_entry = None
    if allow_cache:
        try:
            from crawl import cond_cache

            cond_entry = cond_cache.lookup(url)
            if cond_entry and cond_entry.get("fresh") and cond_entry.get("page") is not None:
                cached_p = cond_entry["page"]
                cached_p.elapsed = time.time() - t0
                return cached_p
        except Exception:
            cond_entry = None

    ic_mod = _capsule_mod("identity_coherence")
    edge_mod = _capsule_mod("edge_negotiator")
    tp_mod = _capsule_mod("transport_pool")
    hdrs = ic_mod.coherent_chrome_headers() if ic_mod else {"User-Agent": UA_DEFAULT, "Accept-Language": "en-US,en;q=0.9"}
    hdrs["Accept"] = edge_mod.EDGE_ACCEPT_MARKDOWN if edge_mod else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    hdrs["Accept-Encoding"] = "gzip, deflate, br, zstd"
    if cond_entry and not cond_entry.get("fresh"):
        if cond_entry.get("etag"):
            hdrs["If-None-Match"] = cond_entry["etag"]
        if cond_entry.get("last_modified"):
            hdrs["If-Modified-Since"] = cond_entry["last_modified"]
    if headers:
        hdrs.update(headers)
    if cookies:
        hdrs["Cookie"] = cookies.strip() if isinstance(cookies, str) else "; ".join(
            f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name")
        )

    eff_proxy = proxy or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or None
    proxies = {"http": eff_proxy, "https": eff_proxy} if eff_proxy else None

    if tls_backend in {"primp", "wreq", "impit"}:
        alt_explicit = _try_alt_tls(
            url,
            backend=tls_backend,
            headers=hdrs,
            timeout=timeout,
            proxy=eff_proxy,
            private=private,
            max_bytes=max_bytes,
            query=query,
        )
        if alt_explicit is not None:
            return alt_explicit

    try:
        # Avoid curl_cffi eagerly pulling markdownify -> bs4 -> soupsieve -> lxml (+141ms cold import & RAM)
        import sys as _sys
        import types as _types

        if "markdownify" not in _sys.modules:
            _md_stub = _types.ModuleType("markdownify")
            _md_stub.markdownify = lambda *a, **k: ""
            _sys.modules["markdownify"] = _md_stub
        from curl_cffi import CurlOpt, requests as cr
    except ImportError as exc:
        p.error = f"curl_cffi missing: {exc}"
        p.elapsed = time.time() - t0
        return p

    cr_unpatched = getattr(cr.get, "__module__", "").startswith("curl_cffi")

    last_err = ""
    for attempt in range(max_retries + 1):
        cur = url
        hop_hdrs = dict(hdrs)
        prev_url: str | None = None
        try:
            for hop in range(7):
                cur, ips = validate_public_url(cur, allow_private=private)
                cur_origin = _origin_of(cur) or ("http", "", 80)
                if prev_url is not None:
                    hop_hdrs = redact_headers_for_redirect(hop_hdrs, prev_url, cur)
                prev_url = cur
                kw: dict = {
                    "impersonate": "chrome",
                    "timeout": timeout,
                    "headers": hop_hdrs,
                    "allow_redirects": False,
                }
                if proxies:
                    kw["proxies"] = proxies
                if cr_unpatched:
                    kw["stream"] = True
                if cr_unpatched and tp_mod is not None and not proxies and ips:
                    sch, host, port = cur_origin
                    origin_key = f"{sch}://{host}:{port}"
                    with tp_mod.CURL_POOL.borrow() as sess, tp_mod.H2_TRACKER.acquire_stream(origin_key):
                        pin_opts = tp_mod.CURL_POOL.apply_ip_pin(sess, host, port, ips[0])
                        if pin_opts:
                            kw["curl_options"] = pin_opts
                        r = sess.get(cur, **kw)
                        tp_mod.H2_TRACKER.record_protocol(origin_key, getattr(r, "http_version", 2))
                        raw_bytes = _read_bounded_response(r, max_bytes=max_bytes) if not (300 <= r.status_code < 400) else b""
                else:
                    if proxies:
                        p.meta["proxy_dns_unpinned"] = True
                    elif cr_unpatched and ips:
                        sch, host, port = cur_origin
                        if ":" not in host and not host.replace(".", "").isdigit():
                            kw["curl_options"] = {CurlOpt.RESOLVE: [f"{host}:{port}:{ips[0]}"]}
                    r = cr.get(cur, **kw)
                    raw_bytes = _read_bounded_response(r, max_bytes=max_bytes) if not (300 <= r.status_code < 400) else b""

                if 300 <= r.status_code < 400 and r.headers.get("location"):
                    cur = urllib.parse.urljoin(cur, r.headers["location"].strip())
                    continue
                p.status = int(r.status_code)
                if p.status == 304 and allow_cache and cond_entry is not None:
                    with contextlib.suppress(Exception):
                        from crawl import cond_cache

                        touched = cond_cache.touch_not_modified(
                            url,
                            etag=r.headers.get("etag"),
                            last_modified=r.headers.get("last-modified"),
                        )
                        if touched is not None:
                            touched.elapsed = time.time() - t0
                            return touched
                if p.status in RETRYABLE_STATUSES and attempt < max_retries:
                    last_err = f"HTTP {p.status}"
                    break
                ctype = r.headers.get("content-type", "")
                resp_hdr_map = {str(k).lower(): str(v) for k, v in (r.headers or {}).items()}
                signals = edge_mod.parse_content_signals(resp_hdr_map) if edge_mod else parse_content_signals_headers(resp_hdr_map)
                enc = getattr(r, "encoding", None) or "utf-8"
                body = raw_bytes.decode(enc, errors="replace")
                if edge_mod and ("text/markdown" in ctype.lower() or "text/x-markdown" in ctype.lower()):
                    edge_md = edge_mod.extract_edge_markdown_payload(body, resp_hdr_map)
                    p.title = str(edge_md.get("title") or "")
                    p.markdown = str(edge_md.get("markdown") or "")
                    p.text = str(edge_md.get("text") or "")
                    p.meta.update(edge_md.get("meta") or {})
                elif "text/markdown" in ctype.lower() or "text/x-markdown" in ctype.lower():
                    p.markdown = p.text = body.strip()
                elif "json" in ctype.lower():
                    p.markdown = "```json\n" + body[:200000] + "\n```"
                    p.text = body
                else:
                    p.html = body
                    p.title = html_title(body)
                    p.markdown, p.text, p.links = to_markdown_with_links(body, str(r.url), query=query)
                    # Next.js App Router RSC:1 pure-HTTP Flight upgrade when HTML shell is sparse
                    if edge_mod and tp_mod and cr_unpatched and p.ok() and looks_js_only(p.html, p.text) and edge_mod.supports_nextjs_rsc_flight(resp_hdr_map, body):
                        with contextlib.suppress(Exception), tp_mod.CURL_POOL.borrow() as rsc_sess:
                            if not proxies and ips:
                                sch, host, port = cur_origin
                                tp_mod.CURL_POOL.apply_ip_pin(rsc_sess, host, port, ips[0])
                            rsc_r = rsc_sess.get(cur, headers=edge_mod.build_rsc_flight_headers(hop_hdrs), timeout=min(12, timeout), proxies=proxies, allow_redirects=False)
                            if 200 <= rsc_r.status_code < 300 and "x-component" in (rsc_r.headers.get("content-type") or "").lower():
                                from crawl.hydration import extract_rsc_flight

                                rsc_md, rsc_txt = extract_rsc_flight(rsc_r.text)
                                if len(rsc_txt) > len(p.text):
                                    p.markdown, p.text = rsc_md, rsc_txt
                                    p.meta["hydration_source"] = "rsc_flight_direct"
                p.meta["content_type"] = ctype
                p.meta["final_url"] = str(r.url)
                p.meta["resolved_ips"] = ips
                p.meta["attempts"] = attempt + 1
                p.meta["content_signals"] = {
                    "retention_mode": signals.retention_mode,
                    "allow_persistent_storage": signals.allow_persistent_storage,
                }
                alt_link = edge_mod.discover_alternate_markdown_url(resp_hdr_map.get("link", ""), str(r.url)) if edge_mod else None
                if alt_link:
                    p.meta["alternate_markdown_link"] = alt_link
                etag_val = str(r.headers.get("etag") or "").strip()
                lm_val = str(r.headers.get("last-modified") or "").strip()
                if etag_val:
                    p.meta["etag"] = etag_val
                if lm_val:
                    p.meta["last_modified"] = lm_val
                ra_val = _parse_retry_after(str(r.headers.get("retry-after") or ""))
                if ra_val is not None:
                    p.meta["retry_after"] = ra_val
                is_chal = looks_challenged(p.status, p.html, p.text)
                if p.status >= 400:
                    p.error = f"HTTP {p.status}"
                if tls_backend == "auto" and cr_unpatched and (p.status == 403 or is_chal):
                    alt_page = _try_alt_tls(
                        url,
                        backend="auto",
                        headers=hdrs,
                        timeout=timeout,
                        proxy=eff_proxy,
                        private=private,
                        max_bytes=max_bytes,
                        query=query,
                    )
                    if alt_page is not None and alt_page.ok() and not looks_challenged(alt_page.status, alt_page.html, alt_page.text):
                        if allow_cache:
                            with contextlib.suppress(Exception):
                                from crawl import cond_cache

                                cond_cache.store(
                                    alt_page,
                                    etag=alt_page.meta.get("etag", ""),
                                    last_modified=alt_page.meta.get("last_modified", ""),
                                )
                        return alt_page
                if allow_cache and signals.allow_persistent_storage and p.ok() and not is_chal:
                    with contextlib.suppress(Exception):
                        from crawl import cond_cache

                        cinfo = cond_cache.store(p, etag=etag_val, last_modified=lm_val)
                        p.meta["sha256"] = cinfo.get("sha256", "")
                        p.meta["simhash64"] = cinfo.get("simhash64", "")
                        p.meta["content_changed"] = bool(cinfo.get("content_changed", True))
                p.elapsed = time.time() - t0
                return p
            else:
                p.error = "Redirect limit exceeded"
                p.elapsed = time.time() - t0
                return p
        except NetGuardError as exc:
            p.status = 0
            p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
            p.elapsed = time.time() - t0
            return p
        except Exception as exc:
            last_err = scrub_credentials(f"{type(exc).__name__}: {exc}")
            if attempt >= max_retries:
                p.error = last_err
                p.elapsed = time.time() - t0
                return p
        time.sleep((0.4 * (2 ** attempt)) + random.uniform(0.05, 0.25))

    p.error = last_err or "HTTP retries exhausted"
    p.elapsed = time.time() - t0
    return p
