"""Thin OSS-first web fetch & browser router (`curl_cffi` H2 pool / Rust `wreq` / `primp` + `html-to-markdown` + `trafilatura` + `obscura` + `cf` + `scrapling` + `crawl4ai` + warm parallel `ego` + `pinchtab`)."""

from __future__ import annotations

import asyncio
import atexit
import base64
import concurrent.futures
import contextlib
import json
import os
import queue
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wsc.cache import cached_http_get, check_robots_txt, get_preferred_engine, record_domain_affinity
from wsc.config import APP_ROOT, find_bin, is_module_enabled, run_cmd
from wsc.net_guard import NetGuardError, is_safe_subresource_url, scrub_credentials, strip_cross_origin_headers, validate_public_url
from wsc.warc import write_response

_MAX_BYTES = 8 * 1024 * 1024
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HREF_RE = re.compile(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\'#][^"\']*)["\']', re.I)
_NEXT_DATA_RE = re.compile(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)
_FM_TITLE_RE = re.compile(r"(?im)^title:\s*[\"']?(.+?)[\"']?\s*$")
_ALT_MD_LINK_RE = re.compile(
    r'<([^>]+)>\s*;\s*[^>]*rel=["\']?alternate["\']?[^>]*type=["\']?text/markdown["\']?'
    r'|<([^>]+)>\s*;\s*[^>]*type=["\']?text/markdown["\']?[^>]*rel=["\']?alternate["\']?',
    re.I,
)
_CACHE_MAX_AGE_RE = re.compile(r"max-age\s*=\s*(\d+)", re.I)


def parse_content_signals(headers: dict[str, str] | None) -> dict[str, Any]:
    """Parse Cloudflare `Content-Signal` and `X-Robots-Tag` headers (most-restrictive-wins)."""
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    sig = hdrs.get("content-signal", "").lower()
    robots = hdrs.get("x-robots-tag", "").lower()
    no_store = any(tok in robots for tok in ("noindex", "noarchive", "noai", "noimageai")) or "ai-input=no" in sig or "use=immediate" in sig
    return {
        "content_signal": sig,
        "x_robots_tag": robots,
        "allow_cache": not no_store and "no-store" not in hdrs.get("cache-control", "").lower(),
        "vary_rsc": "rsc" in hdrs.get("vary", "").lower(),
    }


def _parse_edge_markdown(body: str) -> tuple[str, str]:
    clean = (body or "").strip()
    title = ""
    if m := _FRONTMATTER_RE.match(clean):
        if mt := _FM_TITLE_RE.search(m.group(1)):
            title = mt.group(1).strip()
        clean = clean[m.end() :].strip()
    if not title:
        if mh := re.search(r"(?m)^#\s+(.+)$", clean):
            title = mh.group(1).strip()
    return title, clean


def _find_alternate_markdown_url(link_hdr: str, base_url: str) -> str:
    if not link_hdr:
        return ""
    m = _ALT_MD_LINK_RE.search(link_hdr)
    if not m:
        return ""
    href = (m.group(1) or m.group(2) or "").strip()
    cand = urllib.parse.urljoin(base_url, href)
    return cand if urllib.parse.urlsplit(cand).netloc.lower() == urllib.parse.urlsplit(base_url).netloc.lower() else ""


def run_async(coro: Any) -> Any:
    """Safely run an async coroutine whether or not the caller is already inside an asyncio event loop (e.g. MCPServer)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


@dataclass
class Page:
    url: str
    status: int = 0
    engine: str = "http"
    title: str = ""
    markdown: str = ""
    text: str = ""
    html: str = ""
    links: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 400 and bool((self.markdown or self.text).strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "status": self.status,
            "engine": self.engine,
            "title": self.title,
            "markdown": self.markdown,
            "links": self.links[:100],
            "elapsed_ms": round(self.elapsed_ms, 1),
            "error": self.error,
            "meta": self.meta,
        }


def _extract_next_data_text(html: str) -> str:
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        return ""
    try:
        obj = json.loads(m.group(1))
        props = (obj.get("props") or {}).get("pageProps") if isinstance(obj, dict) else None
        if not props:
            return ""
        chunks: list[str] = []

        def _walk(v: Any, depth: int = 0) -> None:
            if depth > 6 or len(chunks) > 80:
                return
            if isinstance(v, str) and len(v.strip()) >= 25 and not v.strip().startswith(("http://", "https://")):
                chunks.append(v.strip())
            elif isinstance(v, dict):
                for val in v.values():
                    _walk(val, depth + 1)
            elif isinstance(v, list):
                for val in v[:40]:
                    _walk(val, depth + 1)

        _walk(props)
        return "\n\n".join(dict.fromkeys(chunks))[:16000]
    except Exception:
        return ""


def html_to_md(html: str, base_url: str = "") -> tuple[str, str, list[str]]:
    """Distill HTML to Markdown using `selectolax` pruning + Rust `html-to-markdown` + `trafilatura` + `__NEXT_DATA__`."""
    if not (html or "").strip():
        return "", "", []
    m = _TITLE_RE.search(html)
    title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    links: list[str] = []
    if base_url:
        seen: set[str] = set()
        for raw in _HREF_RE.findall(html)[:300]:
            ab = urllib.parse.urljoin(base_url, raw.strip())
            if ab.startswith(("http://", "https://")) and ab not in seen:
                seen.add(ab)
                links.append(ab)
    cleaned_html = html
    with contextlib.suppress(Exception):
        from selectolax.lexbor import LexborHTMLParser

        tree = LexborHTMLParser(html)
        # Preserve KaTeX LaTeX formulas cleanly before html-to-markdown conversion
        for katex in tree.css(".katex-display, .katex"):
            ann = katex.css_first('annotation[encoding="application/x-tex"]')
            if ann and (tex := (ann.text() or "").strip()):
                is_disp = "katex-display" in (katex.attributes.get("class") or "")
                katex.replace_with(f"$$\n{tex}\n$$" if is_disp else f"${tex}$")
        for tag in ("script", "style", "noscript", "svg", "nav", "footer"):
            for node in tree.css(tag):
                node.decompose()
        if tree.body and tree.body.html:
            cleaned_html = tree.body.html
    md = ""
    with contextlib.suppress(Exception):
        import html_to_markdown

        res = html_to_markdown.convert(cleaned_html)
        md = str(getattr(res, "content", res) or "").strip()
    if len(md) < 120:
        with contextlib.suppress(Exception):
            import trafilatura

            ext = trafilatura.extract(html, url=base_url or None, output_format="markdown", include_links=True)
            if ext and len(ext.strip()) > len(md):
                md = ext.strip()
    # Firecrawl production lesson: two-pass full-DOM fallback when pruned main-content extraction yields thin text
    if len(md) < 120:
        with contextlib.suppress(Exception):
            import html_to_markdown

            raw_res = html_to_markdown.convert(html)
            raw_md = str(getattr(raw_res, "content", raw_res) or "").strip()
            if len(raw_md) > len(md):
                md = raw_md
    if len(md) < 120:
        if hyd := _extract_next_data_text(html):
            if len(hyd) > len(md):
                md = hyd
    return title, md, links


class _CurlH2Pool:
    """Persistent HTTP/2 `curl_cffi` Session pool (`use_thread_local_curl=False`, never pools `private=True`)."""

    def __init__(self, max_size: int = 16) -> None:
        self._pool: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=max_size)

    @contextlib.contextmanager
    def borrow(self, *, private: bool = False):
        from curl_cffi import CurlOpt, requests as cr

        if private:
            sess = cr.Session(impersonate="chrome", use_thread_local_curl=False)
            try:
                yield sess
            finally:
                with contextlib.suppress(Exception):
                    sess.close()
            return
        try:
            sess = self._pool.get_nowait()
        except queue.Empty:
            sess = cr.Session(impersonate="chrome", use_thread_local_curl=False)
        try:
            yield sess
        except Exception:
            with contextlib.suppress(Exception):
                sess.close()
            raise
        else:
            with contextlib.suppress(Exception):
                sess.cookies.clear()
                if pinned := getattr(sess, "_wsc_pinned", None):
                    sess._wsc_unpin = list(dict.fromkeys([*(getattr(sess, "_wsc_unpin", None) or []), *pinned]))
                    sess._wsc_pinned = []
                sess.curl_options.pop(CurlOpt.RESOLVE, None)
            try:
                self._pool.put_nowait(sess)
            except queue.Full:
                with contextlib.suppress(Exception):
                    sess.close()

    def close_all(self) -> None:
        while True:
            try:
                s = self._pool.get_nowait()
            except queue.Empty:
                break
            with contextlib.suppress(Exception):
                s.close()


_H2_POOL = _CurlH2Pool()
atexit.register(_H2_POOL.close_all)


_WREQ_CLIENT: Any = None
_WREQ_LOCK = threading.Lock()


def _get_wreq_client() -> Any:
    global _WREQ_CLIENT
    with _WREQ_LOCK:
        if _WREQ_CLIENT is None:
            import wreq

            emu = getattr(wreq.Emulation, "Chrome136", getattr(wreq.Emulation, "Chrome131"))
            _WREQ_CLIENT = wreq.Client(emulation=emu)
        return _WREQ_CLIENT


def _fetch_wreq(url: str, *, timeout: float, headers: dict[str, str] | None, private: bool) -> Page:
    """Fetch via persistent Rust `wreq` HTTP/2+3 client pool with Chrome TLS JA4."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="http:wreq_rust")
    try:
        async def _go() -> tuple[int, str, str, str]:
            client = _get_wreq_client()
            resp = await client.get(url, headers=headers or {"Accept": "text/markdown, text/html;q=0.9"})
            st = resp.status.as_int() if hasattr(resp.status, "as_int") else int(resp.status)
            return st, str(resp.url), str(resp.headers.get("content-type") or "").lower(), await resp.text()

        status, final_url, ctype, body = run_async(_go())
        final_url, _ = validate_public_url(final_url, allow_private=private)
        p.url, p.status = final_url, status
        p.meta.update({"content_type": ctype, "final_url": final_url})
        if "text/markdown" in ctype:
            p.title, p.markdown = _parse_edge_markdown(body)
            p.text = p.markdown
            p.meta["edge_markdown"] = True
        else:
            p.html = body
            p.title, p.markdown, p.links = html_to_md(body, final_url)
            p.text = p.markdown
        if status >= 400:
            p.error = f"HTTP {status}"
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_http(
    url: str,
    *,
    timeout: float,
    headers: dict[str, str] | None,
    proxy: str | None,
    private: bool,
    use_cache: bool = True,
    record_warc: Path | None = None,
    follow_alt_md: bool = True,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="http")
    base_hdrs = {"Accept": "text/markdown, text/html;q=0.9, */*;q=0.8", **(headers or {})}
    final_holder = [url]

    def _raw_h2_send(req_hdrs: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        from curl_cffi import CurlOpt

        cur, seed_origin = url, None
        proxies = {"http": proxy, "https": proxy} if proxy else None
        with _H2_POOL.borrow(private=private) as sess:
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
                if status == 304:
                    r.close()
                    final_holder[0] = cur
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
                return status, resp_hdrs, b"".join(chunks)
            raise NetGuardError("redirect_limit", state="redirect_limit")

    try:
        cache_info: dict[str, Any] = {}
        if use_cache and record_warc is None:
            status, resp_hdrs, raw, cache_info = cached_http_get(url, headers=base_hdrs, send_raw=_raw_h2_send)
        else:
            status, resp_hdrs, raw = _raw_h2_send(base_hdrs)
        cur = final_holder[0]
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
        if "text/markdown" in ctype:
            p.title, p.markdown = _parse_edge_markdown(body)
            p.text = p.markdown
            p.meta["edge_markdown"] = True
        else:
            if follow_alt_md and status == 200 and (alt_url := _find_alternate_markdown_url(resp_hdrs.get("link", ""), cur)):
                alt = _fetch_http(alt_url, timeout=min(timeout, 12.0), headers=headers, proxy=proxy, private=private, use_cache=use_cache, follow_alt_md=False)
                if alt.ok() and alt.meta.get("edge_markdown"):
                    alt.meta["alternate_markdown_from"] = cur
                    return alt
            p.html = body
            p.title, p.markdown, p.links = html_to_md(body, cur)
            p.text = p.markdown
        if record_warc is not None and sig.get("allow_cache", True):
            with contextlib.suppress(Exception):
                write_response(record_warc, url=cur, status=status, body=raw, headers=resp_hdrs)
        if status >= 400:
            p.error = f"HTTP {status}"
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        if not proxy:
            fb = _fetch_wreq(url, timeout=timeout, headers=base_hdrs, private=private)
            if fb.ok():
                return fb
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_obscura(url: str, *, timeout: float, stealth: bool = True, proxy: str | None = None, private: bool = False) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="obscura")
    if not is_module_enabled("browser_obscura"):
        p.error = "detached: browser_obscura disabled"
        return p
    exe = find_bin("obscura.exe", "obscura")
    if not exe:
        p.error = "obscura binary not installed"
        return p
    cmd = [exe, "fetch", url, "--dump", "html", "-q", "--timeout", str(int(max(5, timeout)))]
    if stealth:
        cmd.append("--stealth")
    if proxy:
        cmd.extend(["--proxy", proxy])
    if private:
        cmd.append("--allow-private-network")
    try:
        rc, out_b, err_b = run_cmd(cmd, timeout=timeout + 15.0)
        body = out_b.decode("utf-8", errors="replace")
        p.status = 200 if rc == 0 else 0
        if rc != 0:
            p.error = (err_b.decode("utf-8", errors="replace").strip().splitlines() or ["obscura failed"])[-1][:240]
        else:
            p.html = body
            p.title, p.markdown, p.links = html_to_md(body, url)
            p.text = p.markdown
            p.meta["runtime"] = "rust_native_obscura"
    except Exception as exc:
        p.error = scrub_credentials(str(exc))
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_cf(url: str, *, timeout: float, headers: dict[str, str] | None, private: bool) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="cf-browser-run")
    if private or headers:
        p.error = "rejected: cf-browser-run only supports public URLs without caller headers"
        return p
    if not is_module_enabled("browser_cf"):
        p.error = "detached: browser_cf disabled (enable in local/overlay.toml)"
        return p
    acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    tok = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if acct and tok:
        req = urllib.request.Request(
            f"https://api.cloudflare.com/client/v4/accounts/{acct}/browser-rendering/markdown",
            data=json.dumps({"url": url}).encode("utf-8"),
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                obj = json.loads(r.read().decode("utf-8", errors="replace"))
            if not obj.get("success"):
                p.error = f"cf_api_error: {(obj.get('errors') or [])[:1]}"
            else:
                p.status, p.markdown, p.text = 200, str(obj.get("result") or "").strip(), str(obj.get("result") or "").strip()
                p.meta.update({"offload": "cloudflare_rest", "local_ram_mb": 0})
        except Exception as exc:
            p.error = scrub_credentials(str(exc))
    elif cf_bin := find_bin("cf.cmd", "cf.exe", "cf"):
        try:
            rc, out_b, err_b = run_cmd([cf_bin, "browser-run", "quick-action", "markdown", "--url", url, "-q"], timeout=timeout)
            out = out_b.decode("utf-8", errors="replace").strip()
            if rc != 0:
                p.error = (err_b.decode("utf-8", errors="replace").strip() or out)[:240]
            else:
                if out.startswith('"') and out.endswith('"'):
                    with contextlib.suppress(ValueError):
                        out = str(json.loads(out))
                p.status, p.markdown, p.text = 200, out.strip(), out.strip()
                p.meta.update({"offload": "cloudflare_cli", "local_ram_mb": 0})
        except Exception as exc:
            p.error = scrub_credentials(str(exc))
    else:
        p.error = "unconfigured: install/login `cf` CLI or set CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN"
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_scrapling(url: str, *, timeout: float, stealth: bool = True, private: bool = False) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="scrapling")
    if not is_module_enabled("browser_scrapling"):
        p.error = "detached: browser_scrapling disabled"
        return p
    try:
        from scrapling.fetchers import Fetcher, StealthyFetcher
        from wsc.net_guard import is_safe_subresource_url

        if stealth:
            def _guard_page(page: Any) -> Any:
                if not private and hasattr(page, "route"):
                    page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                return page

            resp = StealthyFetcher.fetch(
                url,
                headless=True,
                real_chrome=True,
                network_idle=True,
                pierce_shadow=True,
                block_ads=True,
                timeout=int(timeout * 1000),
                page_action=_guard_page,
            )
        else:
            resp = Fetcher.get(url, timeout=timeout)
        final_url = str(getattr(resp, "url", url) or url)
        validate_public_url(final_url, allow_private=private)
        body = str(getattr(resp, "html_content", "") or getattr(resp, "body", b"").decode("utf-8", "replace"))
        p.status = int(getattr(resp, "status", 200) or 200)
        p.url, p.html = final_url, body
        p.title, p.markdown, p.links = html_to_md(body, final_url)
        p.text = p.markdown
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_crawl4ai(url: str, *, timeout: float, private: bool = False) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="crawl4ai")
    if not is_module_enabled("browser_crawl4ai"):
        p.error = "detached: browser_crawl4ai disabled"
        return p

    async def _run() -> Any:
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator
        from wsc.net_guard import is_safe_subresource_url

        bcfg = BrowserConfig(headless=True, chrome_channel="chrome", channel="chrome", memory_saving_mode=True, text_mode=True, verbose=False)
        md_gen = DefaultMarkdownGenerator(content_filter=PruningContentFilter())
        rcfg = CrawlerRunConfig(page_timeout=int(timeout * 1000), markdown_generator=md_gen, verbose=False)
        async with AsyncWebCrawler(config=bcfg) as crawler:
            if not private and hasattr(crawler.crawler_strategy, "set_hook"):
                async def _before_goto(page: Any, context: Any, url: str = "", **kw: Any) -> Any:
                    await page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                    return page

                crawler.crawler_strategy.set_hook("before_goto", _before_goto)
            return await crawler.arun(url=url, config=rcfg)

    try:
        res = run_async(_run())
        final_url = str(getattr(res, "url", url) or url)
        validate_public_url(final_url, allow_private=private)
        p.url = final_url
        p.status = int(getattr(res, "status_code", 200) or 200)
        if not getattr(res, "success", False):
            p.error = str(getattr(res, "error_message", "crawl4ai failed"))[:240]
        else:
            p.html = str(getattr(res, "html", "") or "")
            md_obj = getattr(res, "markdown", "")
            p.markdown = str(getattr(md_obj, "fit_markdown", "") or getattr(md_obj, "raw_markdown", "") or md_obj or "").strip()
            p.text = p.markdown
            p.title, _, p.links = html_to_md(p.html, final_url)
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


_EGO_WORKER_JS = """import net from 'node:net'; import dns from 'node:dns';
const C = __CFG__;
for (const s of await listTaskSpaces()) if (String(s.name||'').startsWith(C.prefix)) try { await (await taskSpace(s.name)).finish({ keep: [] }); } catch {}
const sock = net.connect(C.port, '127.0.0.1'), active = new Set();
let closed = false, idle = null, inFlight = 0, buf = '';
const badIp = (a) => { const s = String(a||'').toLowerCase().replace(/^\\[|\\]$/g,'').split('%')[0]; return !s || s.startsWith('::ffff:') || s==='::1' || s==='::' || s.startsWith('64:ff9b:') || s.startsWith('2002:') || s.startsWith('2001:0:') || /^ff[0-9a-f]{2}:/.test(s) || /^f[cd][0-9a-f]{2}:/.test(s) || /^fe[89ab][0-9a-f]:/.test(s) || /^(0\\.|10\\.|127\\.|169\\.254\\.|192\\.168\\.|172\\.(1[6-9]|2\\d|3[01])\\.|100\\.(6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.|198\\.1[89]\\.|22[4-9]\\.|2[345]\\d\\.)/.test(s); };
const blocked = async (raw) => { try { const u = new URL(String(raw||'')); if ((u.protocol!=='http:'&&u.protocol!=='https:')||u.username||u.password) return true; const h=u.hostname.toLowerCase().replace(/^\\[|\\]$/g,'').replace(/\\.+$/,''); if (!h||h==='localhost'||h==='metadata.goog'||h==='metadata.google.internal'||h.endsWith('.local')||h.endsWith('.internal')) return true; if (net.isIP(h)) return badIp(h); const addrs=await dns.promises.lookup(h,{all:true}); return !addrs.length||addrs.some(x=>badIp(x.address)); } catch { return true; } };
const send = (o) => { if (!closed) try { sock.write(JSON.stringify(o) + '\\n'); } catch {} };
const stop = async () => { if (closed) return; closed = true; clearTimeout(idle); for (const sp of Array.from(active)) try { await sp.finish({ keep: [] }); } catch {} active.clear(); try { sock.destroy(); } catch {} process.exit(0); };
const bump = () => { clearTimeout(idle); if (inFlight <= 0) idle = setTimeout(stop, 90000); };
const handle = async (r) => {
  if (r.token !== C.token) return send({ id: r.id, ok: false, error: 'auth' });
  if (r.cmd === 'quit') { send({ id: r.id, ok: true }); return stop(); }
  inFlight++; clearTimeout(idle); let space = null;
  try {
    space = await taskSpace(r.spaceName); active.add(space);
    const page = space.page('p1');
    if (!r.allowPrivate && typeof page.route === 'function') await page.route('**/*', async (rt) => (await blocked(rt.request().url())) ? rt.abort('blockedbyclient') : rt.continue());
    await page.goto(r.url, { timeout: r.timeoutMs });
    const doc = await page.evaluate(() => { const n = performance.getEntriesByType('navigation')[0]; return { final_url: location.href, title: document.title||'', status: n && typeof n.responseStatus==='number' ? n.responseStatus : 200, html: document.documentElement ? document.documentElement.outerHTML.slice(0, 4000000) : '', text_len: document.body ? (document.body.innerText||'').trim().length : 0 }; });
    let snapshot = '';
    if (doc.text_len < 120 && typeof page.snapshot === 'function') try { snapshot = String(await page.snapshot({ scope: 'full_page' })).slice(0, 120000); } catch {}
    send({ id: r.id, ok: true, ...doc, snapshot });
  } catch (e) { send({ id: r.id, ok: false, error: String(e?.message || e).slice(0, 240) }); }
  finally { if (space) { active.delete(space); try { await space.finish({ keep: [] }); } catch {} } inFlight = Math.max(0, inFlight - 1); bump(); }
};
bump(); sock.setEncoding('utf8');
sock.on('connect', () => send({ ready: true, token: C.token })); sock.on('close', stop); sock.on('error', stop);
sock.on('data', (ch) => { buf += ch; for (let nl; (nl = buf.indexOf('\\n')) !== -1;) { const raw = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1); if (raw) try { void handle(JSON.parse(raw)); } catch {} } });
await new Promise(() => {});"""


class _EgoWarmPool:
    """Warm multiplexed Ego-Lite reverse-loopback worker (supports parallel isolated TaskSpaces)."""

    def __init__(self) -> None:
        self._lock, self._wlock = threading.Lock(), threading.Lock()
        self._sem = threading.Semaphore(4)
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._pending: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._token, self._exe, self._id = "", "", 0

    def _reader(self, sock: socket.socket) -> None:
        rd = None
        try:
            rd = sock.makefile("r", encoding="utf-8", errors="replace")
            while line := rd.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                with self._lock:
                    slot = self._pending.pop(int(msg.get("id") or 0), None) if self._sock is sock else None
                if slot is not None:
                    slot[1].append(msg)
                    slot[0].set()
        except OSError:
            pass
        finally:
            if rd is not None:
                with contextlib.suppress(OSError):
                    rd.close()
            with contextlib.suppress(OSError):
                sock.close()
            with self._lock:
                if self._sock is sock:
                    for ev, box in self._pending.values():
                        box.append({"ok": False, "error": "ego-lite worker closed"})
                        ev.set()
                    self._pending.clear()
                    self._sock = None

    def _start_locked(self, exe: str, timeout: float) -> None:
        self._close_locked()
        srv, tok, proc, conn, rd = socket.socket(socket.AF_INET, socket.SOCK_STREAM), secrets.token_hex(16), None, None, None
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(timeout)
        cfg = json.dumps({"port": srv.getsockname()[1], "token": tok, "prefix": f"wsc-p{os.getpid()}-"})
        uri = "data:text/javascript;base64," + base64.b64encode(_EGO_WORKER_JS.replace("__CFG__", cfg).encode()).decode("ascii")
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            proc = subprocess.Popen([exe, "nodejs", "-e", f"await import({json.dumps(uri)})"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            conn, _ = srv.accept()
            conn.settimeout(timeout)
            rd = conn.makefile("r", encoding="utf-8", errors="replace")
            hello = json.loads(rd.readline() or "{}")
            rd.close()
            rd = None
            if not hello.get("ready") or hello.get("token") != tok:
                raise RuntimeError("ego-lite handshake failed")
            conn.settimeout(None)
            self._proc, self._sock, self._token, self._exe = proc, conn, tok, exe
            threading.Thread(target=self._reader, args=(conn,), daemon=True).start()
        except Exception:
            for obj in (rd, conn):
                if obj is not None:
                    with contextlib.suppress(OSError):
                        obj.close()
            if proc is not None:
                with contextlib.suppress(OSError):
                    proc.kill()
                    proc.wait(timeout=1.0)
            raise
        finally:
            srv.close()

    def request(self, exe: str, url: str, *, timeout: float, allow_private: bool) -> dict[str, Any]:
        with self._sem:
            ev, box = threading.Event(), []
            with self._lock:
                if not self._proc or self._proc.poll() is not None or self._exe != exe or not self._sock:
                    self._start_locked(exe, min(max(timeout, 8.0), 20.0))
                self._id += 1
                rid, sock, tok = self._id, self._sock, self._token
                assert sock is not None
                self._pending[rid] = (ev, box)
            wire = (json.dumps({"id": rid, "token": tok, "url": url, "timeoutMs": int(timeout * 1000), "allowPrivate": allow_private, "spaceName": f"wsc-p{os.getpid()}-r{rid}-{secrets.token_hex(3)}"}) + "\n").encode()
            try:
                with self._wlock:
                    sock.sendall(wire)
            except OSError:
                with self._lock:
                    self._pending.pop(rid, None)
                    self._close_locked()
                raise
            if not ev.wait(timeout=timeout):
                with self._lock:
                    self._pending.pop(rid, None)
                raise TimeoutError(f"ego-lite timed out after {timeout:.1f}s")
            return box[0] if box else {"ok": False, "error": "empty ego-lite reply"}

    def _close_locked(self) -> None:
        sock, proc = self._sock, self._proc
        self._sock = self._proc = None
        if sock:
            with contextlib.suppress(OSError):
                sock.settimeout(1.0)
                with self._wlock:
                    sock.sendall((json.dumps({"id": 0, "token": self._token, "cmd": "quit"}) + "\n").encode())
            with contextlib.suppress(OSError):
                sock.close()
        if proc and proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(OSError):
                    proc.wait(timeout=1.0)

    def close(self) -> None:
        with self._lock:
            self._close_locked()


_EGO_POOL = _EgoWarmPool()
atexit.register(_EGO_POOL.close)


def _fetch_ego(url: str, *, timeout: float, private: bool) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="ego-lite")
    if not is_module_enabled("browser_ego"):
        p.error = "detached: browser_ego disabled (enable in local/overlay.toml)"
        return p
    exe = find_bin("ego-browser.exe", "ego-browser", extra=(Path.home() / ".local/share/ego/active_version_dir/ego-browser.exe",))
    if not exe:
        p.error = "ego-browser binary not found"
        return p
    try:
        data = _EGO_POOL.request(exe, url, timeout=timeout, allow_private=private)
        if not data.get("ok"):
            p.error = str(data.get("error") or "ego-lite failed")[:240]
        else:
            final_url, _ = validate_public_url(str(data.get("final_url") or url), allow_private=private)
            p.status, p.html, p.url = int(data.get("status") or 200), str(data.get("html") or ""), final_url
            p.title, p.markdown, p.links = html_to_md(p.html, final_url)
            snap = str(data.get("snapshot") or "").strip()
            if snap and len(p.markdown) < 120 and len(snap) > len(p.markdown):
                p.markdown = snap
            p.text = p.markdown
            p.meta.update({"isolation": "ego_warm_multiplexed_taskspace", "ego_snapshot_chars": len(snap)})
    except Exception as exc:
        p.error = scrub_credentials(str(exc))
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_pinchtab(url: str, *, timeout: float) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="pinchtab")
    if not is_module_enabled("browser_pinchtab"):
        p.error = "detached: browser_pinchtab disabled"
        return p
    exe = find_bin("pinchtab.exe", "pinchtab")
    if not exe:
        p.error = "pinchtab binary not found"
        return p
    try:
        rc, _, err_b = run_cmd([exe, "nav", url], timeout=timeout)
        if rc == 0:
            rc2, txt_b, _ = run_cmd([exe, "text"], timeout=15.0)
            if rc2 == 0:
                txt = txt_b.decode("utf-8", errors="replace").strip()
                p.status, p.markdown, p.text = 200, txt, txt
                p.elapsed_ms = (time.perf_counter() - t0) * 1000
                return p
        p.error = (err_b.decode("utf-8", errors="replace").strip() or f"pinchtab rc={rc} (start `pinchtab server` first)")[:240]
    except Exception as exc:
        p.error = scrub_credentials(str(exc))
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_cloakbrowser(url: str, *, timeout: float, proxy: str | None = None, private: bool = False) -> Page:
    """Fetch via locally installed CloakBrowser stealth Chromium 158 Pro binary with SSRF route guard."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="cloakbrowser")
    if not is_module_enabled("browser_antibot"):
        p.error = "detached: browser_antibot disabled"
        return p
    try:
        if not os.environ.get("CLOAKBROWSER_CACHE_DIR"):
            d_cache = APP_ROOT / "browsers" / "cloakbrowser"
            if d_cache.is_dir():
                os.environ["CLOAKBROWSER_CACHE_DIR"] = str(d_cache)
                if not os.environ.get("CLOAKBROWSER_BINARY_PATH"):
                    for cand_exe in sorted(d_cache.glob("chromium-*/chrome.exe"), reverse=True):
                        if cand_exe.is_file():
                            os.environ["CLOAKBROWSER_BINARY_PATH"] = str(cand_exe)
                            break
        import cloakbrowser

        kw: dict[str, Any] = {"headless": True}
        if proxy:
            kw["proxy"] = proxy
        br = cloakbrowser.launch(**kw)
        try:
            pg = br.new_page()
            if not private:
                pg.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
            resp = pg.goto(url, timeout=int(timeout * 1000), wait_until="domcontentloaded")
            final_url, _ = validate_public_url(str(pg.url or url), allow_private=private)
            p.url, p.status = final_url, int(resp.status) if resp is not None else 200
            p.html = pg.content()
            p.title, p.markdown, p.links = html_to_md(p.html, final_url)
            p.text = p.markdown
            if p.status >= 400:
                p.error = f"HTTP {p.status}"
        finally:
            with contextlib.suppress(Exception):
                br.close()
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def _fetch_camoufox(url: str, *, timeout: float, private: bool = False) -> Page:
    """Fetch via locally installed Camoufox anti-detect Firefox with SSRF route guard."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="camoufox")
    if not is_module_enabled("browser_antibot"):
        p.error = "detached: browser_antibot disabled"
        return p
    try:
        from camoufox.sync_api import Camoufox

        with Camoufox(headless=True) as br:
            pg = br.new_page()
            if not private:
                pg.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
            resp = pg.goto(url, timeout=int(timeout * 1000), wait_until="domcontentloaded")
            final_url, _ = validate_public_url(str(pg.url or url), allow_private=private)
            p.url, p.status = final_url, int(resp.status) if resp is not None else 200
            p.html = pg.content()
            p.title, p.markdown, p.links = html_to_md(p.html, final_url)
            p.text = p.markdown
            if p.status >= 400:
                p.error = f"HTTP {p.status}"
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def fetch_batch_stealth(urls: list[str], *, max_pages: int = 4, timeout: float = 35.0, private: bool = False) -> dict[str, Any]:
    """Deep Scrapling 0.5 pooled `AsyncStealthySession(max_pages=...)` parallel stealth fetcher (reuses one browser + tab pool)."""
    if not is_module_enabled("browser_scrapling"):
        return {"ok": False, "error": "detached: browser_scrapling disabled", "pages": []}
    clean_urls: list[str] = []
    for u in urls:
        try:
            cu, _ = validate_public_url(u, allow_private=private)
            clean_urls.append(cu)
        except NetGuardError:
            continue
    if not clean_urls:
        return {"ok": False, "error": "no valid public URLs", "pages": []}

    async def _run() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        from scrapling.fetchers import AsyncStealthySession

        pages: list[dict[str, Any]] = []
        pool_stats: dict[str, Any] = {}
        async with AsyncStealthySession(
            headless=True,
            real_chrome=True,
            max_pages=max(1, min(int(max_pages), 8)),
            pierce_shadow=True,
            block_ads=True,
            timeout=int(timeout * 1000),
        ) as session:
            async def _one(u: str) -> dict[str, Any]:
                t0 = time.perf_counter()
                p = Page(url=u, engine="scrapling:AsyncStealthySession")
                try:
                    async def _guard_async(page: Any) -> Any:
                        if not private and hasattr(page, "route"):
                            await page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                        return page

                    resp = await session.fetch(u, page_action=_guard_async)
                    final_url, _ = validate_public_url(str(getattr(resp, "url", u) or u), allow_private=private)
                    body = str(getattr(resp, "html_content", "") or getattr(resp, "body", b"").decode("utf-8", "replace"))
                    p.url, p.status, p.html = final_url, int(getattr(resp, "status", 200) or 200), body
                    p.title, p.markdown, p.links = html_to_md(body, final_url)
                    p.text = p.markdown
                except Exception as exc:
                    p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
                p.elapsed_ms = (time.perf_counter() - t0) * 1000
                return p.to_dict()

            pages = list(await asyncio.gather(*(_one(u) for u in clean_urls)))
            if hasattr(session, "get_pool_stats"):
                with contextlib.suppress(Exception):
                    pool_stats = dict(session.get_pool_stats())
        return pages, pool_stats

    pages, pool_stats = run_async(_run())
    return {"ok": True, "engine": "scrapling:AsyncStealthySession", "count": len(pages), "pool_stats": pool_stats, "pages": pages}


def discover_shadow_apis(url: str, *, timeout: float = 30.0, private: bool = False) -> dict[str, Any]:
    """Unbrowse-style Shadow API discovery using Scrapling 0.5 native `StealthySession(record_requests=True)` network recorder."""
    if not is_module_enabled("browser_scrapling"):
        return {"ok": False, "error": "detached: browser_scrapling disabled", "apis": []}
    try:
        clean_url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "apis": []}

    try:
        from scrapling.fetchers import StealthySession

        apis: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        with StealthySession(headless=True, real_chrome=True, network_idle=True, block_ads=True, record_requests=True, max_recorded_requests=150, timeout=int(timeout * 1000)) as sess:
            def _guard_sync(page: Any) -> Any:
                if not private and hasattr(page, "route"):
                    page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                return page

            sess.fetch(clean_url, page_action=_guard_sync)
            recs = sess.network.search(limit=150) if hasattr(sess, "network") else []
            for r in recs or []:
                req_url = str(getattr(r, "url", "") or (r.get("url") if isinstance(r, dict) else ""))
                method = str(getattr(r, "method", "GET") or (r.get("method") if isinstance(r, dict) else "GET")).upper()
                status = int(getattr(r, "status", 200) or (r.get("status") if isinstance(r, dict) else 200))
                hdrs = getattr(r, "response_headers", None) or getattr(r, "headers", None) or (r.get("response_headers") if isinstance(r, dict) else {}) or {}
                ctype = str({str(k).lower(): str(v) for k, v in dict(hdrs).items()}.get("content-type", "")).lower()
                if "json" not in ctype and "/api/" not in req_url.lower() and "graphql" not in req_url.lower():
                    continue
                try:
                    safe_u, _ = validate_public_url(req_url, allow_private=private, resolve_dns=False)
                except NetGuardError:
                    continue
                key = (method, safe_u.split("?", 1)[0])
                if key not in seen:
                    seen.add(key)
                    apis.append({"method": method, "url": scrub_credentials(safe_u), "status": status, "content_type": ctype})
        return {"ok": True, "engine": "scrapling:network_recorder", "page_url": clean_url, "count": len(apis), "apis": apis}
    except Exception as exc:
        return {"ok": False, "engine": "scrapling:network_recorder", "page_url": clean_url, "error": scrub_credentials(str(exc)), "apis": []}


def fetch(
    url: str,
    *,
    engine: str = "auto",
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    stealth: bool = True,
    private: bool = False,
    use_cache: bool = True,
    respect_robots: bool = False,
    record_warc: Path | None = None,
) -> Page:
    """Unified SSRF-safe entry point with official `hishel` RFC 9111 cache, `protego` robots.txt, domain affinity, and real OSS engines."""
    try:
        clean_url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        return Page(url=scrub_credentials(url), engine=engine, error=scrub_credentials(f"{exc.state}: {exc.reason}"))

    if respect_robots and not private:
        rb = check_robots_txt(clean_url, lambda u: _fetch_http(u, timeout=6.0, headers=None, proxy=proxy, private=False, use_cache=True, follow_alt_md=False).text)
        if not rb.get("allowed", True):
            return Page(url=clean_url, status=451, engine="robots_protego", error="disallowed_by_robots_txt", meta={"robots": rb})

    eng = (engine or "auto").strip().lower()
    has_auth = bool(headers and any(k.lower() in {"authorization", "cookie", "x-api-key", "x-auth-token"} for k in headers))
    cache_ok = use_cache and is_module_enabled("cache_watch") and not private and not has_auth and not os.environ.get("PYTEST_CURRENT_TEST")

    if eng == "wreq":
        return _fetch_wreq(clean_url, timeout=timeout, headers=headers, private=private)
    if eng in {"http", "primp"}:
        return _fetch_http(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private, use_cache=cache_ok, record_warc=record_warc)
    if eng == "obscura":
        return _fetch_obscura(clean_url, timeout=timeout, stealth=stealth, proxy=proxy, private=private)
    if eng in {"cf", "cf-browser-run"}:
        return _fetch_cf(clean_url, timeout=timeout, headers=headers, private=private)
    if eng == "scrapling":
        return _fetch_scrapling(clean_url, timeout=timeout, stealth=stealth, private=private)
    if eng in {"crawl4ai", "c4ai"}:
        return _fetch_crawl4ai(clean_url, timeout=timeout, private=private)
    if eng in {"ego", "ego-lite"}:
        return _fetch_ego(clean_url, timeout=timeout, private=private)
    if eng == "pinchtab":
        return _fetch_pinchtab(clean_url, timeout=timeout)
    if eng in {"cloak", "cloakbrowser"}:
        return _fetch_cloakbrowser(clean_url, timeout=timeout, proxy=proxy, private=private)
    if eng == "camoufox":
        return _fetch_camoufox(clean_url, timeout=timeout, private=private)

    # Domain affinity fast-path: skip wasted HTTP round-trip on domains known to require browser rendering
    if cache_ok and (pref := get_preferred_engine(clean_url)) in {"obscura", "cf-browser-run", "scrapling", "crawl4ai", "cloakbrowser"}:
        cand = fetch(clean_url, engine=pref, timeout=timeout, headers=headers, proxy=proxy, stealth=stealth, private=private, use_cache=False)
        if cand.ok():
            cand.meta["domain_affinity_hit"] = pref
            return cand

    chain: list[dict[str, Any]] = []
    p = _fetch_http(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private, use_cache=cache_ok, record_warc=record_warc)
    if p.ok() and len(p.markdown) >= 120:
        return p
    chain.append({"engine": p.engine, "status": p.status, "error": p.error, "chars": len(p.markdown)})

    for name, fn in (
        ("obscura", lambda: _fetch_obscura(clean_url, timeout=timeout, stealth=stealth, proxy=proxy, private=private)),
        ("cf", lambda: _fetch_cf(clean_url, timeout=timeout, headers=headers, private=private)),
        ("scrapling", lambda: _fetch_scrapling(clean_url, timeout=timeout, stealth=stealth, private=private)),
        ("crawl4ai", lambda: _fetch_crawl4ai(clean_url, timeout=timeout, private=private)),
        ("cloakbrowser", lambda: _fetch_cloakbrowser(clean_url, timeout=timeout, proxy=proxy, private=private)),
    ):
        cand = fn()
        if cand.ok() and (not p.ok() or len(cand.markdown) >= len(p.markdown)):
            cand.meta["fallback_chain"] = chain
            if cache_ok:
                record_domain_affinity(clean_url, cand.engine.split(":", 1)[0])
            return cand
        chain.append({"engine": name, "status": cand.status, "error": cand.error})
    p.meta["fallback_chain"] = chain
    return p
