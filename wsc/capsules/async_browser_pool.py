"""Upgrade #5 — Multi-Context Async CDP Browser Pool + `150ms` Event Settle + Native W3C `WebMCP`."""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from typing import Any

from browser.settle_webmcp import (
    SETTLE_AND_WEBMCP_JS,
    attach_page_network_observers,
    build_chromium_launch_kwargs,
    normalize_playwright_cookies,
    split_context_and_auth_headers,
)
from core.env import ensure_playwright_env
from core.net_guard import NetGuardError, is_safe_subresource_url, scrub_credentials, validate_public_url
from wsc.contracts import CapsuleManifest, ContractCase, FetchOutcome, FetchRequest
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="async_browser_pool",
    slot="browser",
    version="3.0.0",
    spdx_license="MIT",
    description="Async multi-context Patchright CDP multiplexer with 150ms event settle, Shadow-API learning, and WebMCP discovery.",
    optional_deps=("patchright",),
    contracts=(ContractCase(name="event_settle_probe", url="https://quotes.toscrape.com/js/", expect_status=200, min_chars=40),),
)
_BLOCKED_TYPES = frozenset({"image", "media", "font", "stylesheet"})


class AsyncMultiplexedBrowserPool:
    """Runs an asyncio loop multiplexing up to `max_concurrency` isolated BrowserContexts on one Chromium."""

    def __init__(self, *, idle_ttl_sec: float = 180.0, max_contexts: int = 80, max_concurrency: int = 8) -> None:
        self.idle_ttl_sec = float(os.environ.get("WSC_POOL_IDLE_TTL_SEC", idle_ttl_sec))
        self.max_contexts = max(1, int(os.environ.get("WSC_POOL_MAX_CONTEXTS", max_contexts)))
        self.max_concurrency = max(1, int(os.environ.get("WSC_POOL_CONCURRENCY", max_concurrency)))
        self._guard = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._pw: Any = None
        self._browser: Any = None
        self._browser_proxy: str | None = None
        self._sem: asyncio.Semaphore | None = None
        self._browser_lock: asyncio.Lock | None = None
        self._contexts_served = self._since_launch = self._total_restarts = self._inflight_fetches = 0
        self._active = False
        self._last_used_at = self._last_mono = 0.0

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._guard:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            ready = threading.Event()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop, self._sem, self._browser_lock = loop, asyncio.Semaphore(self.max_concurrency), asyncio.Lock()
                loop.create_task(self._idle_reaper())
                ready.set()
                loop.run_forever()

            self._thread = threading.Thread(target=_runner, name="wsc-async-cdp-pool", daemon=True)
            self._thread.start()
            ready.wait(timeout=5.0)
            assert self._loop is not None
            return self._loop

    async def _idle_reaper(self) -> None:
        while True:
            await asyncio.sleep(10.0)
            if self._browser is not None and self._inflight_fetches == 0 and self.idle_ttl_sec > 0 and (time.monotonic() - self._last_mono) >= self.idle_ttl_sec:
                assert self._browser_lock is not None
                async with self._browser_lock:
                    if self._inflight_fetches == 0:
                        await self._close_browser_locked()

    async def _close_browser_locked(self) -> None:
        self._active = False
        for obj, method in ((self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                with contextlib.suppress(Exception):
                    await getattr(obj, method)()
        self._browser = self._pw = self._browser_proxy = None
        self._since_launch = 0

    async def _ensure_browser(self, proxy: str | None) -> Any:
        assert self._browser_lock is not None
        launch_kw, eff_proxy = build_chromium_launch_kwargs(proxy)
        async with self._browser_lock:
            disconnected = bool(self._browser is not None and hasattr(self._browser, "is_connected") and not self._browser.is_connected())
            if self._browser is not None and (disconnected or self._since_launch >= self.max_contexts or eff_proxy != self._browser_proxy):
                if not disconnected and self._inflight_fetches > 1:
                    if eff_proxy != self._browser_proxy:
                        dl = time.monotonic() + 15.0
                        while self._inflight_fetches > 1 and time.monotonic() < dl:
                            await asyncio.sleep(0.05)
                    else:
                        return self._browser
                await self._close_browser_locked()
            if self._browser is None:
                ensure_playwright_env()
                from patchright.async_api import async_playwright

                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(**launch_kw)
                self._browser_proxy, self._since_launch, self._active = eff_proxy, 0, True
                self._total_restarts += 1
            return self._browser

    async def _fetch_coro(self, kw: dict[str, Any]) -> Any:
        from crawl.hydration import extract_hydration_markdown
        from crawl.models import Page, extract_links, to_markdown

        assert self._sem is not None
        async with self._sem:
            t0 = time.time()
            url, timeout, private = str(kw["url"]), int(kw.get("timeout", 60)), bool(kw.get("private", False))
            screenshot = kw.get("screenshot")
            block_assets = bool(kw.get("block_assets", True)) and not bool(screenshot)
            p = Page(url=url, engine="pool")
            try:
                url, _ = validate_public_url(url, allow_private=private)
            except NetGuardError as exc:
                p.error, p.elapsed = scrub_credentials(f"{exc.state}: {exc.reason}"), time.time() - t0
                return p

            ctx = pg = None
            self._inflight_fetches += 1
            try:
                browser = await self._ensure_browser(kw.get("proxy"))
                safe_hdrs, origin_auth_hdrs = split_context_and_auth_headers(kw.get("headers"))
                ctx_kw: dict[str, Any] = {"viewport": {"width": 1440, "height": 900}, "locale": "en-US"}
                if safe_hdrs:
                    ctx_kw["extra_http_headers"] = safe_hdrs
                ctx = await browser.new_context(**ctx_kw)
                pw_ck = normalize_playwright_cookies(kw.get("cookies"), url)
                if pw_ck:
                    await ctx.add_cookies(pw_ck)
                pg = await ctx.new_page()
                captured_chunks, exchanges, (route_fn, inflight_fn) = attach_page_network_observers(
                    pg, seed_url=url, private=private, block_assets=block_assets, blocked_types=_BLOCKED_TYPES,
                    is_safe_url_fn=is_safe_subresource_url, same_origin_auth_headers=origin_auth_hdrs,
                )
                await pg.route("**/*", route_fn)

                resp = await pg.goto(url, timeout=max(5000, timeout * 1000), wait_until="domcontentloaded")
                settle_info: dict[str, Any] = {}
                wait = kw.get("wait")
                if wait is not None:
                    try:
                        await pg.wait_for_timeout(max(50, int(float(wait) * 1000)))
                    except (TypeError, ValueError):
                        await pg.wait_for_selector(str(wait), timeout=max(3000, min(timeout * 1000, 15000)))
                else:
                    dl = time.monotonic() + 1.2
                    while inflight_fn() > 0 and time.monotonic() < dl:
                        await asyncio.sleep(0.04)
                    with contextlib.suppress(Exception):
                        settle_info = await pg.evaluate(SETTLE_AND_WEBMCP_JS, {"quietMs": 140, "maxWaitMs": 2000}) or {}

                final_url = str(pg.url or url)
                validate_public_url(final_url, allow_private=private)
                p.status = int(resp.status) if resp is not None else 200
                p.record_content_signals(getattr(resp, "headers", None))
                if p.status >= 400 and not p.error:
                    p.error = f"HTTP {p.status}"
                p.html, p.title = await pg.content(), await pg.title()
                p.markdown, p.text = to_markdown(p.html, final_url, query=kw.get("query"))
                if len(p.text or p.markdown) < 120 and captured_chunks:
                    h_md, h_txt, h_kind = extract_hydration_markdown(p.html, final_url, extra_chunks=captured_chunks, min_chars=80)
                    if h_txt and len(h_txt) > len(p.text):
                        p.markdown, p.text, p.meta["hydration_source"] = h_md, h_txt, h_kind
                p.links = extract_links(p.html, final_url)
                p.meta.update({"final_url": final_url, "browser_engine": "async_cdp_multiplex_pool", "assets_blocked": block_assets, "xhr_captured_chunks": len(captured_chunks), "settle_ms": settle_info.get("settle_ms", 0)})
                if settle_info.get("webmcp_tools"):
                    p.meta["webmcp_tools"] = settle_info["webmcp_tools"]
                if exchanges and p.content_signals.allow_persistent_storage:
                    with contextlib.suppress(Exception):
                        from wsc.registry import get_registry
                        get_registry().call_hook("wsc_learn_shadow_api", page_url=final_url, exchanges=exchanges)
                if screenshot:
                    await pg.screenshot(path=screenshot, full_page=True)
                self._contexts_served += 1
                self._since_launch += 1
                self._last_used_at, self._last_mono = time.time(), time.monotonic()
            except NetGuardError as exc:
                p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
            except Exception as exc:
                p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
            finally:
                self._inflight_fetches = max(0, self._inflight_fetches - 1)
                for handle in (pg, ctx):
                    if handle is not None:
                        with contextlib.suppress(Exception):
                            await handle.close()
            p.elapsed = time.time() - t0
            return p

    def fetch_page(self, url: str, **kwargs: Any) -> Any:
        fut = asyncio.run_coroutine_threadsafe(self._fetch_coro({"url": url, **kwargs}), self._ensure_loop())
        return fut.result(timeout=float(kwargs.get("timeout", 60)) + 20.0)

    def stats(self) -> dict[str, Any]:
        return {"active": self._active, "mode": "async_multiplex", "max_concurrency": self.max_concurrency, "contexts_served": self._contexts_served, "total_restarts": self._total_restarts, "idle_ttl_sec": self.idle_ttl_sec, "max_contexts": self.max_contexts, "last_used_at": self._last_used_at}

    def shutdown(self, timeout: float = 8.0) -> None:
        with self._guard:
            loop, t = self._loop, self._thread
            if loop is None or t is None or not t.is_alive():
                return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._close_browser_locked(), loop).result(timeout=timeout)
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2.0)
        with self._guard:
            self._loop = self._thread = None
            self._active = False


class AsyncBrowserPoolCapsule:
    MANIFEST = MANIFEST

    def __init__(self) -> None:
        self.pool = AsyncMultiplexedBrowserPool()

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST

    @hookimpl
    def wsc_render_browser(self, request: FetchRequest) -> FetchOutcome:
        p = self.pool.fetch_page(request.url, timeout=int(request.timeout), proxy=request.proxy, cookies=request.cookies, headers=request.headers or None, private=request.private, query=request.query)
        return FetchOutcome(url=p.url, final_url=p.meta.get("final_url", p.url), status=p.status, engine=p.engine, title=p.title, html=p.html, markdown=p.markdown, text=p.text, links=p.links, meta=p.meta, signals=p.content_signals, error=p.error, elapsed_ms=round(p.elapsed * 1000.0, 2))


def create_capsule() -> AsyncBrowserPoolCapsule:
    return AsyncBrowserPoolCapsule()
