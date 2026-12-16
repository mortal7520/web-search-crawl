"""L2 stealth & anti-bot browsers (`Scrapling` with `page_setup` pre-nav SSRF guard + `AsyncStealthySession` + `ProxyRotator`, `CloakBrowser` Chromium 158 Pro, and `Camoufox` Firefox)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from typing import Any

from wsc.fetch.batch import Batch, page_row
from wsc.fetch.distill import html_to_md, parse_content_signals
from wsc.kernel.config import APP_ROOT, decode_http_bytes, find_chrome, run_async
from wsc.kernel.models import Page
from wsc.kernel.net_guard import NetGuardError, async_is_safe_subresource_url, is_safe_subresource_url, scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled


def _use_real_chrome() -> bool:
    return bool(find_chrome())


def fetch_scrapling(
    url: str,
    *,
    timeout: float = 35.0,
    stealth: bool = True,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="scrapling")
    if not is_module_enabled("browser_scrapling"):
        p.error = "detached: browser_scrapling disabled"
        return p
    if headers and stealth:
        p.error = "rejected: scrapling stealth browser does not forward arbitrary caller headers"
        return p
    try:
        from scrapling.fetchers import Fetcher, StealthyFetcher

        if stealth:
            # CRITICAL (P0-2): use `page_setup` (runs BEFORE `page.goto()`), NEVER `page_action` (runs AFTER load)!
            def _guard_setup(page: Any) -> Any:
                if not private:
                    if not hasattr(page, "route"):
                        raise NetGuardError("scrapling page.route unavailable (fail-closed)", state="network_policy_rejected")
                    page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                    if hasattr(page, "route_web_socket"):
                        page.route_web_socket("**/*", lambda ws: ws.connect_to_server() if is_safe_subresource_url(ws.url) else ws.close(code=1008, reason="blockedbyclient"))
                return page

            kw: dict[str, Any] = {
                "headless": True,
                "real_chrome": _use_real_chrome(),
                "network_idle": True,
                "pierce_shadow": True,
                "block_ads": True,
                "timeout": int(timeout * 1000),
                "page_setup": _guard_setup,
            }
            if proxy:
                kw["proxy"] = proxy
            resp = StealthyFetcher.fetch(url, **kw)
        else:
            kw_http: dict[str, Any] = {"timeout": timeout, "follow_redirects": False}
            if headers:
                kw_http["headers"] = headers
            if proxy:
                kw_http["proxy"] = proxy
            resp = Fetcher.get(url, **kw_http)

        final_url = str(getattr(resp, "url", url) or url)
        validate_public_url(final_url, allow_private=private)
        body = str(getattr(resp, "html_content", "") or getattr(resp, "body", b"").decode("utf-8", "replace"))
        p.status = int(getattr(resp, "status", 200) or 200)
        p.url, p.html = final_url, body
        p.title, p.markdown, p.links = html_to_md(body, final_url)
        p.text = p.markdown
        if p.status >= 400:
            p.error = f"HTTP {p.status}"
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def fetch_batch_stealth(
    urls: list[str],
    *,
    max_pages: int = 4,
    timeout: float = 35.0,
    proxies: list[str] | None = None,
    private: bool = False,
) -> dict[str, Any]:
    """Scrapling 0.5 pooled `AsyncStealthySession` with pre-nav `page_setup` SSRF guard and optional `ProxyRotator`."""
    batch = Batch(
        urls, "scrapling:AsyncStealthySession", private=private, proxy=proxies[0] if proxies else None,
        disabled="" if is_module_enabled("browser_scrapling") else "detached: browser_scrapling disabled",
    )
    if not batch.requests:
        return batch.report()
    pool_stats: dict[str, Any] = {}

    async def _run() -> None:
        from scrapling.fetchers import AsyncStealthySession

        session_kw: dict[str, Any] = {
            "headless": True,
            "real_chrome": _use_real_chrome(),
            "max_pages": max(1, min(int(max_pages), 8)),
            "pierce_shadow": True,
            "block_ads": True,
            "timeout": int(timeout * 1000),
        }
        if proxies:
            from scrapling.fetchers import ProxyRotator

            session_kw["proxy_rotator"] = ProxyRotator(list(proxies))

        async with AsyncStealthySession(**session_kw) as session:
            async def _one(index: int, u: str) -> None:
                t0 = time.perf_counter()
                p = Page(url=u, engine=batch.engine)
                try:
                    guard_ready = private

                    async def _guard_setup_async(page: Any) -> Any:
                        nonlocal guard_ready
                        if private:
                            return page
                        guard_ready = False
                        try:
                            if not hasattr(page, "route"):
                                raise NetGuardError("scrapling async page.route unavailable (fail-closed)", state="network_policy_rejected")

                            async def _rt_handler(rt: Any) -> None:
                                if await async_is_safe_subresource_url(rt.request.url, allow_private=False):
                                    await rt.continue_()
                                else:
                                    await rt.abort("blockedbyclient")

                            await page.route("**/*", _rt_handler)
                            if hasattr(page, "route_web_socket"):
                                async def _ws_handler(ws: Any) -> None:
                                    if await async_is_safe_subresource_url(ws.url, allow_private=False):
                                        ws.connect_to_server()
                                    else:
                                        await ws.close(code=1008, reason="blockedbyclient")

                                await page.route_web_socket("**/*", _ws_handler)
                            guard_ready = True
                            return page
                        except Exception:
                            # Scrapling logs setup exceptions and proceeds to goto.
                            await page.close()
                            raise

                    resp = await session.fetch(u, page_setup=_guard_setup_async)
                    if not guard_ready:
                        raise NetGuardError("scrapling page guard not verified")
                    p.url = await asyncio.to_thread(batch.check_url, str(getattr(resp, "url", "") or ""))
                    p.status = int(getattr(resp, "status", None) or 0)
                    headers = {str(k).lower(): str(v) for k, v in (getattr(resp, "headers", None) or {}).items()}
                    if headers:
                        p.meta["content_signals"] = parse_content_signals(headers)
                    p.html = getattr(resp, "html_content", "") or decode_http_bytes(
                        getattr(resp, "body", b""), headers.get("content-type", ""), meta=p.meta,
                    )
                    p.title, p.markdown, p.links = html_to_md(p.html, p.url)
                    p.text = p.markdown
                except Exception as exc:
                    p.error = f"{type(exc).__name__}: {exc}"
                p.elapsed_ms = (time.perf_counter() - t0) * 1000
                batch.rows[index] = page_row(p)

            await asyncio.gather(*(_one(i, u) for i, u in batch.requests.items()))
            if hasattr(session, "get_pool_stats"):
                with contextlib.suppress(Exception):
                    pool_stats.update(session.get_pool_stats())

    try:
        run_async(_run())
    except Exception as exc:
        batch.error = f"{type(exc).__name__}: {exc}"
    return {**batch.report(), "pool_stats": pool_stats}


def fetch_cloakbrowser(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    """Fetch via locally installed CloakBrowser stealth Chromium 158 Pro binary with pre-nav SSRF route guard."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="cloakbrowser")
    if not is_module_enabled("browser_antibot"):
        p.error = "detached: browser_antibot disabled"
        return p
    if headers:
        p.error = "rejected: cloakbrowser does not forward arbitrary caller headers"
        return p
    try:
        if not os.environ.get("CLOAKBROWSER_CACHE_DIR"):
            d_cache = APP_ROOT / "browsers" / "cloakbrowser"
            if d_cache.is_dir():
                os.environ["CLOAKBROWSER_CACHE_DIR"] = str(d_cache)
        if not os.environ.get("CLOAKBROWSER_BINARY_PATH"):
            d_cache = APP_ROOT / "browsers" / "cloakbrowser"
            pat = "chromium-*/chrome.exe" if os.name == "nt" else "chromium-*/chrome"
            for cand_exe in sorted(d_cache.glob(pat), reverse=True):
                if cand_exe.is_file():
                    os.environ["CLOAKBROWSER_BINARY_PATH"] = str(cand_exe)
                    break
        import cloakbrowser

        kw: dict[str, Any] = {"headless": True}
        if proxy:
            kw["proxy"] = proxy
        br = cloakbrowser.launch(**kw)
        try:
            pg = br.new_page(service_workers="block") if not private else br.new_page()
            if not private:
                pg.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                if hasattr(pg, "route_web_socket"):
                    pg.route_web_socket("**/*", lambda ws: ws.connect_to_server() if is_safe_subresource_url(ws.url) else ws.close(code=1008, reason="blockedbyclient"))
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


def fetch_camoufox(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    """Fetch via locally installed Camoufox anti-detect Firefox with pre-nav SSRF route guard and explicit proxy forwarding."""
    t0 = time.perf_counter()
    p = Page(url=url, engine="camoufox")
    if not is_module_enabled("browser_antibot"):
        p.error = "detached: browser_antibot disabled"
        return p
    if headers:
        p.error = "rejected: camoufox does not forward arbitrary caller headers"
        return p
    try:
        from camoufox.sync_api import Camoufox

        kw: dict[str, Any] = {"headless": True}
        if proxy:
            kw["proxy"] = {"server": proxy}
        with Camoufox(**kw) as br:
            pg = br.new_page(service_workers="block") if not private else br.new_page()
            if not private:
                pg.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                if hasattr(pg, "route_web_socket"):
                    pg.route_web_socket("**/*", lambda ws: ws.connect_to_server() if is_safe_subresource_url(ws.url) else ws.close(code=1008, reason="blockedbyclient"))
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
