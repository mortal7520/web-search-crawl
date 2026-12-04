"""Lazy-warm, idle-reaped single-process Patchright browser pool with ephemeral BrowserContext isolation."""

from __future__ import annotations

import contextlib
import atexit
import concurrent.futures
import os
import queue
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from core.env import ensure_playwright_env, find_chrome
from core.net_guard import (
    NetGuardError,
    install_playwright_route_guard,
    is_safe_subresource_url,
    scrub_credentials,
    validate_public_url,
)
from crawl.hydration import extract_hydration_markdown
from crawl.models import Page, UA_DEFAULT, extract_links, parse_cookies, to_markdown

_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font", "stylesheet"})
_MAX_XHR_CHUNKS = 24
_MAX_XHR_BYTES = 512 * 1024


@dataclass
class _PoolRequest:
    kind: str  # "fetch" | "shutdown"
    kwargs: dict[str, Any]
    fut: concurrent.futures.Future


class PatchrightPool:
    """Dedicated worker-thread Patchright pool honoring Windows sync Playwright thread-affinity."""

    def __init__(self, *, idle_ttl_sec: float = 180.0, max_contexts: int = 50):
        self.idle_ttl_sec = float(os.environ.get("WSC_POOL_IDLE_TTL_SEC", idle_ttl_sec))
        self.max_contexts = max(1, int(os.environ.get("WSC_POOL_MAX_CONTEXTS", max_contexts)))
        self._lock = threading.RLock()
        self._queue: queue.Queue[_PoolRequest] | None = None
        self._thread: threading.Thread | None = None
        self._contexts_served = 0
        self._total_restarts = 0
        self._active = False
        self._last_used_at = 0.0

    def _ensure_worker_locked(self) -> queue.Queue[_PoolRequest]:
        if self._thread is not None and self._thread.is_alive() and self._queue is not None:
            return self._queue
        q: queue.Queue[_PoolRequest] = queue.Queue()
        self._queue = q
        t = threading.Thread(target=self._worker_loop, args=(q,), name="wsc-patchright-pool", daemon=True)
        self._thread = t
        t.start()
        return q

    def _worker_loop(self, q: queue.Queue[_PoolRequest]) -> None:
        pw = None
        browser = None
        browser_proxy: str | None = None
        contexts_since_launch = 0
        last_activity = 0.0

        def _close_browser() -> None:
            nonlocal pw, browser, browser_proxy, contexts_since_launch
            self._active = False
            if browser is not None:
                with contextlib.suppress(Exception):
                    browser.close()
                browser = None
            if pw is not None:
                with contextlib.suppress(Exception):
                    pw.stop()
                pw = None
            browser_proxy = None
            contexts_since_launch = 0

        def _ensure_browser(proxy: str | None) -> Any:
            nonlocal pw, browser, browser_proxy, contexts_since_launch
            eff_proxy = proxy or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or None
            if browser is not None and (
                contexts_since_launch >= self.max_contexts or eff_proxy != browser_proxy
            ):
                _close_browser()
            if browser is not None:
                try:
                    if hasattr(browser, "is_connected") and not browser.is_connected():
                        _close_browser()
                except Exception:
                    _close_browser()

            if browser is None:
                ensure_playwright_env()
                from patchright.sync_api import sync_playwright

                pw = sync_playwright().start()
                launch_kw: dict[str, Any] = {
                    "headless": True,
                    "args": [
                        "--disable-background-networking",
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                }
                chrome_exe = find_chrome()
                if chrome_exe:
                    launch_kw["executable_path"] = chrome_exe
                if eff_proxy:
                    launch_kw["proxy"] = {"server": eff_proxy}
                browser = pw.chromium.launch(**launch_kw)
                browser_proxy = eff_proxy
                contexts_since_launch = 0
                self._total_restarts += 1
                self._active = True
            return browser

        while True:
            try:
                req = q.get(timeout=15.0)
            except queue.Empty:
                if browser is not None and self.idle_ttl_sec > 0 and (time.monotonic() - last_activity) >= self.idle_ttl_sec:
                    _close_browser()
                continue

            if req.kind == "shutdown":
                _close_browser()
                if not req.fut.done():
                    req.fut.set_result(True)
                return

            try:
                res = self._execute_fetch(_ensure_browser, req.kwargs)
                contexts_since_launch += 1
                self._contexts_served += 1
                last_activity = time.monotonic()
                self._last_used_at = time.time()
                if contexts_since_launch >= self.max_contexts:
                    _close_browser()
                if not req.fut.done():
                    req.fut.set_result(res)
            except BaseException as exc:
                _close_browser()
                if not req.fut.done():
                    req.fut.set_exception(exc)

    def _execute_fetch(self, ensure_browser_fn, kw: dict[str, Any]) -> Page:
        t0 = time.time()
        url = str(kw["url"])
        timeout = int(kw.get("timeout", 60))
        wait = kw.get("wait")
        proxy = kw.get("proxy")
        screenshot = kw.get("screenshot")
        cookies = kw.get("cookies")
        headers = kw.get("headers")
        private = bool(kw.get("private", False))
        block_assets = bool(kw.get("block_assets", True)) and not bool(screenshot)
        capture_xhr = bool(kw.get("capture_xhr", True))
        query = kw.get("query")
        p = Page(url=url, engine="pool")

        try:
            url, _ = validate_public_url(url, allow_private=private)
        except NetGuardError as exc:
            p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
            p.elapsed = time.time() - t0
            return p

        ctx = None
        pg = None
        captured_chunks: list[str] = []
        captured_bytes = 0
        try:
            browser = ensure_browser_fn(proxy)
            ctx_kw: dict[str, Any] = {
                "viewport": {"width": 1440, "height": 900},
                "locale": "en-US",
                "user_agent": UA_DEFAULT,
            }
            if headers:
                ctx_kw["extra_http_headers"] = dict(headers)
            ctx = browser.new_context(**ctx_kw)

            if cookies:
                ck_list = parse_cookies(cookies) if isinstance(cookies, str) else cookies
                parsed = urllib.parse.urlsplit(url)
                origin = f"{parsed.scheme}://{parsed.netloc}/"
                pw_ck = []
                for c in ck_list:
                    item = dict(c)
                    if not item.get("domain"):
                        item.pop("domain", None)
                        item.pop("path", None)
                        item["url"] = origin
                    pw_ck.append(item)
                if pw_ck:
                    ctx.add_cookies(pw_ck)

            pg = ctx.new_page()
            if not install_playwright_route_guard(pg, allow_private=private):
                raise NetGuardError("Pool browser lacks pre-request route guard", state="rejected")

            if block_assets:
                def _asset_filter(route) -> None:
                    rtype = getattr(route.request, "resource_type", "")
                    if rtype in _BLOCKED_RESOURCE_TYPES:
                        with contextlib.suppress(Exception):
                            route.abort("blockedbyclient")
                        return
                    with contextlib.suppress(Exception):
                        route.fallback()

                pg.route("**/*", _asset_filter)

            if capture_xhr:
                def _on_response(resp) -> None:
                    nonlocal captured_bytes
                    if len(captured_chunks) >= _MAX_XHR_CHUNKS or captured_bytes >= _MAX_XHR_BYTES:
                        return
                    with contextlib.suppress(Exception):
                        rurl = str(resp.url or "")
                        if not is_safe_subresource_url(rurl, allow_private=private):
                            return
                        ctype = (resp.headers.get("content-type") or "").lower()
                        if "text/x-component" not in ctype and "application/json" not in ctype:
                            return
                        if int(resp.status or 0) >= 400:
                            return
                        txt = resp.text()
                        if txt and len(txt) <= 200_000:
                            captured_chunks.append(txt)
                            captured_bytes += len(txt)

                pg.on("response", _on_response)

            resp = pg.goto(url, timeout=max(5000, timeout * 1000), wait_until="domcontentloaded")
            if wait is not None:
                try:
                    pg.wait_for_timeout(max(50, int(float(wait) * 1000)))
                except (TypeError, ValueError):
                    pg.wait_for_selector(str(wait), timeout=max(3000, min(timeout * 1000, 15000)))
            else:
                pg.wait_for_timeout(750)

            final_url = str(pg.url or url)
            validate_public_url(final_url, allow_private=private)
            if resp is not None:
                p.status = int(resp.status)
                p.record_content_signals(getattr(resp, "headers", None))
                if p.status >= 400 and not p.error:
                    p.error = f"HTTP {p.status}"
            else:
                p.status = 200
            p.html = pg.content()
            p.title = pg.title()
            p.markdown, p.text = to_markdown(p.html, final_url, query=query)
            if len(p.text or p.markdown) < 120 and captured_chunks:
                h_md, h_txt, h_kind = extract_hydration_markdown(
                    p.html, final_url, extra_chunks=captured_chunks, min_chars=80
                )
                if h_txt and len(h_txt) > len(p.text):
                    p.markdown, p.text = h_md, h_txt
                    p.meta["hydration_source"] = h_kind
            p.links = extract_links(p.html, final_url)
            p.meta["final_url"] = final_url
            p.meta["browser_engine"] = "patchright_pool"
            p.meta["assets_blocked"] = block_assets
            p.meta["xhr_captured_chunks"] = len(captured_chunks)
            if screenshot:
                pg.screenshot(path=screenshot, full_page=True)
        except NetGuardError as exc:
            p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        except Exception as exc:
            p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
        finally:
            if pg is not None:
                with contextlib.suppress(Exception):
                    pg.close()
            if ctx is not None:
                with contextlib.suppress(Exception):
                    ctx.close()
        p.elapsed = time.time() - t0
        return p

    def fetch_page(self, url: str, **kwargs) -> Page:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        req = _PoolRequest(kind="fetch", kwargs={"url": url, **kwargs}, fut=fut)
        with self._lock:
            q = self._ensure_worker_locked()
            q.put(req)
        timeout = float(kwargs.get("timeout", 60)) + 20.0
        return fut.result(timeout=timeout)

    def stats(self) -> dict[str, Any]:
        return {
            "active": self._active,
            "contexts_served": self._contexts_served,
            "total_restarts": self._total_restarts,
            "idle_ttl_sec": self.idle_ttl_sec,
            "max_contexts": self.max_contexts,
            "last_used_at": self._last_used_at,
        }

    def shutdown(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive() or self._queue is None:
                return
            fut: concurrent.futures.Future = concurrent.futures.Future()
            self._queue.put(_PoolRequest(kind="shutdown", kwargs={}, fut=fut))
            t = self._thread
        with contextlib.suppress(Exception):
            fut.result(timeout=timeout)
            t.join(timeout=2.0)
        with self._lock:
            self._thread = None
            self._queue = None
            self._active = False


_DEFAULT_POOL: PatchrightPool | None = None
_POOL_GUARD = threading.Lock()


def get_pool() -> Any:
    global _DEFAULT_POOL
    with _POOL_GUARD:
        if _DEFAULT_POOL is None:
            with contextlib.suppress(Exception):
                from wsc.registry import get_registry

                reg = get_registry()
                if reg.is_active("async_browser_pool"):
                    plug = reg.get_plugin("async_browser_pool")
                    if plug is not None and hasattr(plug, "pool"):
                        _DEFAULT_POOL = plug.pool
                        return _DEFAULT_POOL
            _DEFAULT_POOL = PatchrightPool()
        return _DEFAULT_POOL


def fetch_with_pool(url: str, **kwargs) -> Page:
    return get_pool().fetch_page(url, **kwargs)


def shutdown_pool() -> None:
    global _DEFAULT_POOL
    with _POOL_GUARD:
        pool = _DEFAULT_POOL
    if pool is not None:
        pool.shutdown()


atexit.register(shutdown_pool)
