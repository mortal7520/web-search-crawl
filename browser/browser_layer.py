#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""browser_layer.py —— Windows 原生反检测浏览器层 + TLS 直连探针 + 一致性审计.

2026-11 Windows 升级版（淘汰停更 hexium / 老旧 nodriver）：
  · best                 cloakbrowser (已激活下载时首选) -> fingerprint-chromium (Win x64 150) + patchright 1.64.4 兜底 + Win 字体一致性
  · cloakbrowser         CloakHQ/CloakBrowser 0.7.3 (MIT, 87 处 C++ 源码级补丁, 首选主引擎)
  · fingerprint-chromium Ungoogled Chromium 150 + --fingerprint (Win x64 原生二进制)
  · patchright           Patchright 1.64.4 + 系统真实 Chrome
  · camoufox             Camoufox 0.5.9 (Firefox v158 C++ 指纹注入 + GeoIP)
  · pydoll               autoscrape-labs/pydoll 3.0.1 (MIT, 无 WebDriver 异步 CDP)
  · zendriver            cdpdriver/zendriver 0.18.0 (nodriver 活跃继任者)
  · cdp                  连接现有本机 Chrome (复用登录态)
  · http_tls_probe       curl_cffi 0.17.0 Chrome TLS 指纹直连探测 (带 SSRF 防护)
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Optional

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_HERE_NORM = os.path.normcase(os.path.abspath(os.path.dirname(__file__)))
_ROOT_STR = str(_ROOT)
sys.path[:] = [_ROOT_STR] + [
    p for p in sys.path
    if os.path.normcase(os.path.abspath(p or ".")) != _HERE_NORM and p != _ROOT_STR
]

from core.env import (  # noqa: E402
    BROWSERS_DIR,
    CACHE_DIR,
    ensure_playwright_env,
    ensure_utf8_stdio,
    find_chrome as _core_find_chrome,
    find_fpchromium as _core_find_fpchromium,
    free_port as _free_port,
    is_windows,
)
from core.net_guard import (  # noqa: E402
    NetGuardError,
    install_playwright_route_guard,
    scrub_credentials,
    validate_public_url,
)

ensure_playwright_env()
os.environ.setdefault("CLOAKBROWSER_CACHE_DIR", str(BROWSERS_DIR / "cloakbrowser"))

PROFILE_ROOT = (
    pathlib.Path(os.environ.get("BROWSER_LAYER_HOME", str(CACHE_DIR / "browser-layer")))
    / "profiles"
)
DEFAULT_CDP_PORT = 9222
_CLOAKBROWSER_SEAT = threading.Semaphore(1)

ENGINES = (
    "best",
    "fingerprint-chromium",
    "cloakbrowser",
    "patchright",
    "camoufox",
    "pydoll",
    "zendriver",
    "cdp",
)


def _proxy_playwright(proxy: str | None) -> dict | None:
    if not proxy:
        return None
    p = urllib.parse.urlparse(proxy)
    scheme = {"socks5h": "socks5", "socks5": "socks5", "http": "http", "https": "http"}.get(p.scheme)
    if not scheme:
        raise ValueError(f"unsupported proxy scheme: {p.scheme}")
    d: dict[str, Any] = {"server": f"{scheme}://{p.hostname}:{p.port}"}
    if p.username:
        d["username"] = urllib.parse.unquote(p.username)
        d["password"] = urllib.parse.unquote(p.password or "")
    return d


def _profile_dir(engine: str, name: str, fresh: bool) -> pathlib.Path:
    d = PROFILE_ROOT / f"{engine}-{name}"
    if fresh and d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _find_chrome() -> str | None:
    return _core_find_chrome()


def _find_fpchromium() -> str | None:
    return _core_find_fpchromium()


def _run_coro(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class _PydollPageAdapter:
    """Thin sync wrapper exposing goto / wait_for_timeout / evaluate / title / content / close."""

    def __init__(self, loop: asyncio.AbstractEventLoop, tab: Any):
        self._loop = loop
        self._tab = tab
        self._url = ""

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 60000):
        async def _go():
            await self._tab.go_to(url, timeout=max(5, int(timeout // 1000)))
            self._url = url
        return self._loop.run_until_complete(_go())

    def wait_for_timeout(self, ms: int):
        import time as _t
        _t.sleep(max(0.0, ms / 1000.0))

    def evaluate(self, expr: str):
        js = expr.strip()
        if js.startswith("()=>") or js.startswith("() =>"):
            js = f"({js})()"
        return self._loop.run_until_complete(self._tab.execute_script(js, return_by_value=True))

    def content(self) -> str:
        async def _get():
            attr = self._tab.page_source
            return await attr() if callable(attr) else await attr
        val = self._loop.run_until_complete(_get())
        return str(val or "")

    def title(self) -> str:
        try:
            res = self.evaluate("() => document.title")
            if isinstance(res, dict):
                return str(((res.get("result") or {}).get("result") or {}).get("value") or "")
            return str(res or "")
        except Exception:
            return ""

    @property
    def url(self) -> str:
        try:
            res = self.evaluate("() => location.href")
            if isinstance(res, dict):
                v = ((res.get("result") or {}).get("result") or {}).get("value")
                if v:
                    return str(v)
        except Exception:
            pass
        return self._url

    def close(self):
        try:
            if self._tab is not None and hasattr(self._tab, "close") and self._loop and not self._loop.is_closed():
                self._loop.run_until_complete(self._tab.close())
        except Exception:
            pass
        self._tab = None


class _ZendriverPageAdapter:
    """Thin sync wrapper around zendriver Browser/Tab exposing uniform Page methods."""

    def __init__(self, loop: asyncio.AbstractEventLoop, browser: Any):
        self._loop = loop
        self._browser = browser
        self._tab: Any = None
        self._url = ""

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 60000):
        async def _go():
            return await self._browser.get(url)
        self._tab = self._loop.run_until_complete(_go())
        self._url = url
        return self._tab

    def wait_for_timeout(self, ms: int):
        import time as _t
        _t.sleep(max(0.0, ms / 1000.0))

    def evaluate(self, expr: str):
        if self._tab is None:
            raise RuntimeError("No active zendriver tab; call goto() first")
        js = expr.strip()
        if js.startswith("()=>") or js.startswith("() =>"):
            js = f"({js})()"
        async def _ev():
            try:
                return await self._tab.evaluate(js, return_by_value=True)
            except TypeError:
                return await self._tab.evaluate(js)
        return self._loop.run_until_complete(_ev())

    def content(self) -> str:
        if self._tab is None:
            return ""
        val = self._loop.run_until_complete(self._tab.get_content())
        return str(val or "")

    def title(self) -> str:
        if self._tab is None:
            return ""
        try:
            res = self.evaluate("() => document.title")
            if res is not None:
                return str(res)
        except Exception:
            pass
        return str(getattr(getattr(self._tab, "target", None), "title", "") or "")

    @property
    def url(self) -> str:
        if self._tab is not None:
            try:
                val = self.evaluate("() => location.href")
                if val:
                    return str(val)
            except Exception:
                pass
            turl = getattr(getattr(self._tab, "target", None), "url", None)
            if turl:
                return str(turl)
        return self._url

    def close(self):
        try:
            if self._tab is not None and hasattr(self._tab, "close") and self._loop and not self._loop.is_closed():
                self._loop.run_until_complete(self._tab.close())
        except Exception:
            pass
        self._tab = None


@dataclass
class Browser:
    """Uniform browser handle across Playwright, Patchright, Camoufox, CloakBrowser, Pydoll, Zendriver, and CDP."""

    engine: str
    raw: Any
    kind: str = "playwright"  # playwright | cdp | pydoll | zendriver
    cdp_port: Optional[int] = None
    proxy: Optional[str] = None
    extra: dict = field(default_factory=dict)

    def new_page(self):
        if self.kind in ("playwright", "cdp"):
            return self._ctx().new_page()
        if self.kind == "pydoll":
            loop = self.extra["_loop"]
            tab = loop.run_until_complete(self.raw.start())
            return _PydollPageAdapter(loop, tab)
        if self.kind == "zendriver":
            return _ZendriverPageAdapter(self.extra["_loop"], self.raw)
        raise RuntimeError(f"Unsupported browser kind: {self.kind}")

    def _ctx(self):
        if self.engine == "cdp":
            return self.raw.contexts[0]
        return self.raw

    def pages(self):
        try:
            if self.kind in ("playwright", "cdp"):
                return self._ctx().pages
        except Exception:
            pass
        return []

    def close(self):
        on_close = self.extra.pop("_on_close", None)
        try:
            if self.kind == "playwright":
                if self.extra.get("_cm"):
                    self.extra["_cm"].__exit__(None, None, None)
                else:
                    try:
                        if hasattr(self.raw, "close"):
                            self.raw.close()
                    finally:
                        if self.extra.get("_pw"):
                            self.extra["_pw"].stop()
            elif self.kind == "cdp":
                self.raw.close()
            elif self.kind == "pydoll":
                loop = self.extra.get("_loop")
                if loop and hasattr(self.raw, "stop"):
                    loop.run_until_complete(self.raw.stop())
                if loop:
                    loop.close()
            elif self.kind == "zendriver":
                loop = self.extra.get("_loop")
                if loop and hasattr(self.raw, "stop"):
                    loop.run_until_complete(self.raw.stop())
                if loop:
                    loop.close()
        except Exception:
            pass
        finally:
            if callable(on_close):
                try:
                    on_close()
                except Exception:
                    pass


_DISALLOWED_CHROMIUM_FLAGS = (
    "--remote-allow-origins",
    "--remote-debugging-address",
    "--remote-debugging-port",
    "--host-resolver-rules",
    "--proxy-server",
    "--load-extension",
    "--ignore-certificate-errors",
    "--single-process",
    "--no-sandbox",
    "--disable-web-security",
)


def _validate_extra_args(extra_args: Any) -> list[str]:
    validated: list[str] = []
    for extra_arg in extra_args or []:
        low = str(extra_arg).strip().lower()
        if any(bad in low for bad in _DISALLOWED_CHROMIUM_FLAGS):
            raise ValueError(f"Disallowed unsafe Chromium flag in extra_args: {extra_arg!r}")
        validated.append(str(extra_arg))
    return validated


def _cloakbrowser_ready() -> tuple[bool, str, dict[str, Any]]:
    """Return (ready, reason, details) without prompting or network polling."""
    ensure_playwright_env()
    local_override = os.environ.get("CLOAKBROWSER_BINARY_PATH")
    try:
        import cloakbrowser
        from cloakbrowser.config import get_cache_dir
        from cloakbrowser.license import resolve_license_key
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", {}

    root_cache = str(get_cache_dir())
    try:
        info = cloakbrowser.binary_info()
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", {"root_cache_dir": root_cache}

    has_key = bool(resolve_license_key())
    installed = bool(info.get("installed"))
    details = {
        **info,
        "license_configured": has_key,
        "root_cache_dir": root_cache,
    }
    if local_override:
        if pathlib.Path(local_override).is_file():
            details["binary_path"] = local_override
            details["installed"] = True
            return True, "", details
        return False, f"CLOAKBROWSER_BINARY_PATH missing: {local_override}", details
    if installed and has_key:
        return True, "", details
    if not has_key and not installed:
        return False, "license key and binary not configured (run 'cloakbrowser.cmd login' then 'cloakbrowser.cmd install')", details
    if not has_key:
        return False, "license key not configured (run 'cloakbrowser.cmd login' or set CLOAKBROWSER_LICENSE_KEY)", details
    return False, "binary not downloaded (run 'cloakbrowser.cmd install')", details


def _launch_cloakbrowser(proxy, headless, profile, name, fresh, **kw):
    """CloakBrowser 0.7.3 — 87 C++ stealth patches (MIT)."""
    ensure_playwright_env()
    import cloakbrowser

    d = _profile_dir("cloakbrowser", name, fresh)
    px = _proxy_playwright(proxy)
    cdp_port = None
    args = ["--dns-prefetch-disable"]
    if kw.get("enable_cdp"):
        cdp_port = _free_port(kw.get("cdp_port"))
        args += [
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=http://127.0.0.1,http://localhost,devtools://devtools",
        ]
    args.extend(_validate_extra_args(kw.get("extra_args")))

    ck: dict[str, Any] = {
        "user_data_dir": str(d),
        "headless": headless,
        "args": args,
        "stealth_args": kw.get("stealth_args", True),
    }
    if px:
        ck["proxy"] = px
    for k in (
        "user_agent",
        "viewport",
        "locale",
        "timezone",
        "color_scheme",
        "geoip",
        "humanize",
        "human_preset",
        "human_config",
        "extension_paths",
        "license_key",
        "browser_version",
        "release_channel",
    ):
        if kw.get(k) is not None:
            ck[k] = kw[k]

    raw = cloakbrowser.launch_persistent_context(**ck)
    if hasattr(raw, "set_default_timeout"):
        raw.set_default_timeout(kw.get("timeout_ms", 60000))
    return Browser("cloakbrowser", raw, "playwright", cdp_port=cdp_port, proxy=proxy, extra={"_profile_dir": str(d)})


def _launch_fpchromium(proxy, headless, profile, name, fresh, **kw):
    """Fallback native engine: adryfish/fingerprint-chromium + patchright driver."""
    from patchright.sync_api import sync_playwright

    exe = _find_fpchromium()
    if not exe:
        raise RuntimeError(
            f"fingerprint-chromium binary not found under {BROWSERS_DIR / 'fingerprint-chromium'}"
        )
    d = _profile_dir("fpchromium", name, fresh)
    det_hash = int.from_bytes(hashlib.sha256(str(name).encode("utf-8")).digest()[:4], "big")
    seed = int(kw.get("fingerprint_seed") or (det_hash % 99999) + 1)

    cdp_port = None
    args = [
        f"--fingerprint={seed}",
        f"--fingerprint-platform={kw.get('fp_platform', 'windows')}",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=AutomationControlled",
        f"--lang={kw.get('locale', 'en-US')}",
    ]
    if kw.get("enable_cdp"):
        cdp_port = _free_port(kw.get("cdp_port"))
        args += [
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=http://127.0.0.1,http://localhost,devtools://devtools",
        ]
    if kw.get("webrtc_public_only", True):
        args.append("--force-webrtc-ip-handling-policy=default_public_interface_only")
    args.append("--dns-prefetch-disable")
    if kw.get("window_size", True):
        args.append("--window-size=1440,900")
    args.extend(_validate_extra_args(kw.get("extra_args")))

    pw = sync_playwright().start()
    try:
        launch_kw: dict[str, Any] = {"executable_path": exe, "headless": headless, "args": args}
        px = _proxy_playwright(proxy)
        if px:
            launch_kw["proxy"] = px
        ctx = pw.chromium.launch_persistent_context(str(d), **launch_kw)
        ctx.set_default_timeout(kw.get("timeout_ms", 60000))
        return Browser("fingerprint-chromium", ctx, "playwright", cdp_port=cdp_port, proxy=proxy, extra={"_pw": pw, "exe": exe, "_profile_dir": str(d)})
    except BaseException:
        try:
            pw.stop()
        except Exception:
            pass
        raise


def _launch_patchright(proxy, headless, profile, name, fresh, **kw):
    from patchright.sync_api import sync_playwright

    d = _profile_dir("patchright", name, fresh)
    pw = sync_playwright().start()
    try:
        launch_kw: dict[str, Any] = {
            "headless": headless,
            "viewport": kw.get("viewport", {"width": 1440, "height": 900}),
            "locale": kw.get("locale", "en-US"),
            "timezone_id": kw.get("timezone", "America/New_York"),
        }
        px = _proxy_playwright(proxy)
        if px:
            launch_kw["proxy"] = px
        chrome_exe = _find_chrome()
        if kw.get("channel", True) and chrome_exe:
            launch_kw["executable_path"] = chrome_exe
        ctx = pw.chromium.launch_persistent_context(str(d), **launch_kw)
        return Browser("patchright", ctx, "playwright", proxy=proxy, extra={"_pw": pw, "_profile_dir": str(d)})
    except BaseException:
        try:
            pw.stop()
        except Exception:
            pass
        raise


def _launch_camoufox(proxy, headless, profile, name, fresh, **kw):
    from camoufox.sync_api import Camoufox

    d = _profile_dir("camoufox", name, fresh)
    ck: dict[str, Any] = {
        "headless": headless,
        "persistent_context": True,
        "user_data_dir": str(d),
        "humanize": kw.get("humanize", True),
        "locale": kw.get("locale", "en-US"),
        "geoip": kw.get("geoip", True),
    }
    px = _proxy_playwright(proxy)
    if px:
        ck["proxy"] = px
    if kw.get("block_images"):
        ck["block_images"] = True
    cm = Camoufox(**ck)
    ctx = cm.__enter__()
    return Browser("camoufox", ctx, "playwright", proxy=proxy, extra={"_cm": cm})


def _launch_pydoll(proxy, headless, profile, name, fresh, **kw):
    """autoscrape-labs/pydoll 3.0.1 — zero-WebDriver async CDP Chromium (MIT)."""
    from pydoll.browser.chromium import Chrome
    from pydoll.browser.options import ChromiumOptions

    d = _profile_dir("pydoll", name, fresh)
    opts = ChromiumOptions()
    opts.headless = headless
    chrome_exe = _find_chrome()
    if chrome_exe:
        opts.binary_location = chrome_exe
    opts.add_argument(f"--user-data-dir={d}")
    opts.add_argument("--dns-prefetch-disable")
    if proxy:
        px = urllib.parse.urlparse(proxy)
        if px.username or px.password:
            raise ValueError("pydoll does not support inline proxy credentials safely; use best/patchright/camoufox")
        opts.add_argument(f"--proxy-server={px.scheme}://{px.hostname}:{px.port}")
    loop = asyncio.new_event_loop()
    chrome = Chrome(options=opts)
    return Browser("pydoll", chrome, "pydoll", proxy=proxy, extra={"_loop": loop})


def _launch_zendriver(proxy, headless, profile, name, fresh, **kw):
    """cdpdriver/zendriver 0.18.0 — active successor to nodriver."""
    import zendriver as zd

    d = _profile_dir("zendriver", name, fresh)
    args = ["--dns-prefetch-disable"]
    if proxy:
        px = urllib.parse.urlparse(proxy)
        if px.username or px.password:
            raise ValueError("zendriver does not support inline proxy credentials safely; use best/patchright/camoufox")
        args.append(f"--proxy-server={px.scheme}://{px.hostname}:{px.port}")
    loop = asyncio.new_event_loop()
    br = loop.run_until_complete(
        zd.start(
            headless=headless,
            user_data_dir=str(d),
            browser_executable_path=_find_chrome(),
            browser_args=args,
        )
    )
    return Browser("zendriver", br, "zendriver", proxy=proxy, extra={"_loop": loop})


def _connect_cdp(port: int, **kw):
    import json as _json
    import urllib.request

    cport = int(port)
    if not (1 <= cport <= 65535):
        raise ValueError(f"Invalid CDP port: {port!r}")
    ver_url = f"http://127.0.0.1:{cport}/json/version"
    try:
        with urllib.request.urlopen(urllib.request.Request(ver_url), timeout=3) as resp:
            info = _json.loads(resp.read(65536).decode("utf-8", "replace"))
    except Exception as exc:
        raise RuntimeError(f"No verified Chromium CDP endpoint responding at 127.0.0.1:{cport}: {exc}") from exc
    if not isinstance(info, dict) or not info.get("webSocketDebuggerUrl") or "Browser" not in info:
        raise RuntimeError(f"Endpoint on 127.0.0.1:{cport} is not a Chromium CDP target")

    try:
        from playwright.sync_api import sync_playwright as pw_mod
    except ImportError:
        from patchright.sync_api import sync_playwright as pw_mod
    pw = pw_mod().start()
    b = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cport}")
    return Browser("cdp", b, "cdp", cdp_port=cport, extra={"_pw": pw})


def launch(
    engine: str = "best",
    proxy: str | None = None,
    headless: bool = True,
    profile: str = "default",
    fresh: bool = False,
    **kw,
) -> Browser:
    if engine == "best":
        return best(proxy=proxy, headless=headless, profile=profile, fresh=fresh, **kw)
    if engine == "cdp":
        return connect(int(kw.get("cdp_port") or DEFAULT_CDP_PORT), **kw)
    if engine not in ENGINES:
        raise ValueError(f"engine must be one of {ENGINES}")
    fn = {
        "fingerprint-chromium": _launch_fpchromium,
        "cloakbrowser": _launch_cloakbrowser,
        "patchright": _launch_patchright,
        "camoufox": _launch_camoufox,
        "pydoll": _launch_pydoll,
        "zendriver": _launch_zendriver,
    }[engine]
    return fn(proxy, headless, None, profile, fresh, **kw)


def connect(port: int = DEFAULT_CDP_PORT, **kw) -> Browser:
    return _connect_cdp(port, **kw)


def smart(proxy: str | None = None, target_hint: str | None = None, **kw) -> Browser:
    order = {
        "cloudflare": ("best", "fingerprint-chromium", "patchright", "camoufox"),
        "datadome": ("best", "fingerprint-chromium", "camoufox"),
        "perimeterx": ("camoufox", "best", "fingerprint-chromium"),
        "kasada": ("camoufox", "best", "patchright"),
        "generic": ("best", "fingerprint-chromium", "patchright", "camoufox"),
    }.get((target_hint or "generic").lower(), ("best", "fingerprint-chromium", "patchright", "camoufox"))
    last = None
    for eng in order:
        try:
            return launch(eng, proxy=proxy, **kw)
        except Exception as exc:
            last = exc
            print(f"[browser-layer] {eng} unavailable, trying next: {type(exc).__name__}: {exc}", file=sys.stderr)
    raise RuntimeError(f"All engines failed, last error: {last}")


def best(
    proxy: str | None = None,
    headless: bool = True,
    profile: str = "best",
    fresh: bool = False,
    **kw,
) -> Browser:
    """Default recommended Windows stack: CloakBrowser 0.7.3 (when licensed & installed) -> fingerprint-chromium 150 + patchright 1.64.4 fallback."""
    fp = dict(kw)
    fp.setdefault("geoip", True)
    fp.setdefault("humanize", kw.get("humanize", False))

    b: Browser | None = None
    cb_ready, _cb_reason, _cb_info = _cloakbrowser_ready()
    if cb_ready:
        if _CLOAKBROWSER_SEAT.acquire(blocking=False):
            cb_kw = dict(kw)
            try:
                b = _launch_cloakbrowser(proxy, headless, None, profile, fresh, **cb_kw)
                b.extra["_on_close"] = _CLOAKBROWSER_SEAT.release
            except Exception as exc:
                _CLOAKBROWSER_SEAT.release()
                err_msg = scrub_credentials(f"{type(exc).__name__}: {str(exc)[:140]}")
                print(
                    f"[browser-layer] cloakbrowser unavailable ({err_msg}), falling back to fingerprint-chromium",
                    file=sys.stderr,
                )
        else:
            print(
                "[browser-layer] cloakbrowser seat busy, routing concurrent session to fingerprint-chromium",
                file=sys.stderr,
            )

    if b is None:
        try:
            b = _launch_fpchromium(proxy, headless, None, profile, fresh, **fp)
        except Exception:
            if fp.get("enable_cdp"):
                raise
            b = _launch_patchright(proxy, headless, None, profile, fresh, **fp)

    try:
        b.extra["consistent_fonts"] = _ensure_win_fonts()
    except Exception:
        b.close()
        raise
    return b


def attach(port: int, **kw) -> Browser:
    return _connect_cdp(port, **kw)


def cdp_url(b: Browser) -> str:
    if not b.cdp_port:
        raise RuntimeError("This browser instance does not expose a CDP port")
    return f"http://127.0.0.1:{b.cdp_port}"


def _ensure_win_fonts() -> int:
    if is_windows():
        fonts_dir = pathlib.Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        if not fonts_dir.is_dir():
            return 0
        files = {p.name.lower() for p in fonts_dir.iterdir() if p.is_file()}
        prefixes = ("arial", "times", "calibri", "tahoma", "verdana", "segoe", "msyh", "simsun", "simhei")
        return sum(1 for pref in prefixes if any(fn.startswith(pref) for fn in files))
    try:
        out = subprocess.run(["fc-list"], capture_output=True, text=True, timeout=15).stdout.lower()
    except Exception:
        return 0
    names = (
        "arial", "times new roman", "calibri", "tahoma", "verdana", "segoe",
        "msyh", "simsun", "simhei", "liberation sans", "noto sans cjk",
    )
    return sum(1 for f in names if f in out)


def http_tls_probe(
    url: str,
    *,
    proxy: str | None = None,
    timeout: int = 20,
    impersonate: str = "chrome",
    allow_private: bool = False,
    max_bytes: int = 4 * 1024 * 1024,
) -> dict[str, Any]:
    """Direct curl_cffi TLS-impersonating probe with SSRF/redirect/DNS-pin validation."""
    from curl_cffi import CurlOpt, requests as cr

    cur = url
    cr_unpatched = getattr(cr.get, "__module__", "").startswith("curl_cffi")
    for _hop in range(6):
        cur, ips = validate_public_url(cur, allow_private=allow_private)
        kw: dict[str, Any] = {
            "impersonate": impersonate,
            "timeout": timeout,
            "allow_redirects": False,
            "headers": {"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        }
        if proxy:
            kw["proxies"] = {"http": proxy, "https": proxy}
        raw_bytes = b""
        if cr_unpatched:
            kw["stream"] = True
        if cr_unpatched and not proxy and ips:
            parsed = urllib.parse.urlsplit(cur)
            host = (parsed.hostname or "").strip("[]").lower()
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            host_spec = f"[{host}]" if ":" in host else host
            pin = f"[{ips[0]}]" if ":" in ips[0] else ips[0]
            with cr.Session(curl_options={CurlOpt.RESOLVE: [f"{host_spec}:{port}:{pin}"]}) as sess:
                r = sess.get(cur, **kw)
                if 300 <= r.status_code < 400 and r.headers.get("location"):
                    cur = urllib.parse.urljoin(cur, r.headers["location"].strip())
                    continue
                total = 0
                chunks: list[bytes] = []
                for ch in r.iter_content(chunk_size=65536):
                    if not ch:
                        continue
                    total += len(ch)
                    if total > max_bytes:
                        raise NetGuardError("Probe response exceeded byte budget", state="body_limit")
                    chunks.append(ch)
                raw_bytes = b"".join(chunks)
        else:
            r = cr.get(cur, **kw)
            if 300 <= r.status_code < 400 and r.headers.get("location"):
                cur = urllib.parse.urljoin(cur, r.headers["location"].strip())
                continue
            if hasattr(r, "iter_content"):
                total = 0
                chunks = []
                for ch in r.iter_content(chunk_size=65536):
                    if not ch:
                        continue
                    total += len(ch)
                    if total > max_bytes:
                        raise NetGuardError("Probe response exceeded byte budget", state="body_limit")
                    chunks.append(ch)
                raw_bytes = b"".join(chunks)
            else:
                raw_bytes = r.content or b""
                if len(raw_bytes) > max_bytes:
                    raise NetGuardError("Probe response exceeded byte budget", state="body_limit")
        return {
            "ok": 200 <= r.status_code < 400,
            "url": str(r.url),
            "status": r.status_code,
            "impersonate": impersonate,
            "resolved_ips": ips,
            "content_type": r.headers.get("content-type", ""),
            "bytes": len(raw_bytes),
        }
    raise NetGuardError("Redirect limit exceeded", state="content_error")


CONSISTENCY_JS = """() => {
  const gpu = (() => { try {
      const c = document.createElement('canvas').getContext('webgl');
      const e = c.getExtension('WEBGL_debug_renderer_info');
      return c.getParameter(e.UNMASKED_RENDERER_WEBGL);
    } catch (_) { return 'n/a'; } })();
  return {
    ua: navigator.userAgent,
    platform: navigator.platform,
    webdriver: navigator.webdriver,
    langs: (navigator.languages || []).join(','),
    lang: navigator.language,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    hw: navigator.hardwareConcurrency,
    mem: navigator.deviceMemory || null,
    gpu: gpu,
    screen: `${screen.width}x${screen.height}@${window.devicePixelRatio}`,
    plugins: navigator.plugins.length,
    touch: navigator.maxTouchPoints,
    fontsProbe: (() => {
      const base = ['monospace','sans-serif','serif'];
      const probe = ['Arial','Times New Roman','Calibri','Tahoma','Verdana','Microsoft YaHei','SimSun'];
      const c = document.createElement('canvas').getContext('2d');
      const w = f => { c.font = `72px "${f}", monospace`; return c.measureText('mmmmmmmmmmlli').width; };
      const ref = Object.fromEntries(base.map(b => [b, (()=>{c.font=`72px ${b}`;return c.measureText('mmmmmmmmmmlli').width;})()]));
      return probe.map(f => {
        const ww = w(f);
        return { font: f, present: ww !== ref['monospace'] };
      });
    })(),
    webglVendor: (() => { try {
        const c = document.createElement('canvas').getContext('webgl');
        const e = c.getExtension('WEBGL_debug_renderer_info');
        return c.getParameter(e.UNMASKED_VENDOR_WEBGL);
      } catch (_) { return 'n/a'; } })(),
  };
}"""


def consistency_report(page) -> dict[str, Any]:
    try:
        d = page.evaluate(CONSISTENCY_JS)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}

    ua = (d.get("ua") or "").lower()
    claims_win = "windows" in ua
    claims_mac = "mac os" in ua or "macintosh" in ua
    gpu = str(d.get("gpu") or "")
    gpu_win = any(k in gpu for k in ("Direct3D", "D3D11", "NVIDIA", "AMD", "Intel(R)", "ANGLE")) and "Vulkan" not in gpu
    gpu_software = "SwiftShader" in gpu or "llvmpipe" in gpu or "Software" in gpu
    win_fonts = [f["font"] for f in (d.get("fontsProbe") or []) if f.get("present")]
    has_win_fonts = len(win_fonts) >= 2

    issues: list[str] = []
    if claims_win and not has_win_fonts:
        issues.append(f"UA claims Windows but missing Windows fonts ({len(win_fonts)}/7)")
    if gpu_software:
        issues.append(f"Software GPU renderer detected ({gpu[:60]})")
    if claims_win and gpu and gpu != "n/a" and not gpu_win and not gpu_software:
        issues.append(f"UA claims Windows but GPU shape mismatches ({gpu[:60]})")
    if d.get("webdriver"):
        issues.append("navigator.webdriver is truthy")
    if claims_win and d.get("platform") not in ("Win32", "Win64", None):
        issues.append(f"platform={d.get('platform')} conflicts with Windows UA")

    d["_verdict"] = {
        "issues": issues,
        "ok": not issues,
        "windows_fonts_found": win_fonts,
        "claims": "windows" if claims_win else ("macos" if claims_mac else "linux/other"),
        "gpu_software": gpu_software,
    }
    return d


def selftest(proxy: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for eng in ("best", "patchright"):
        b = None
        pg = None
        try:
            b = launch(eng, proxy=proxy, headless=True, profile=f"st-{eng}", fresh=True)
            pg = b.new_page()
            install_playwright_route_guard(pg, allow_private=False)
            pg.goto("https://example.com/", wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(1500)
            rep = consistency_report(pg)
            out[eng] = rep.get("_verdict", rep)
        except Exception as exc:
            out[eng] = {"error": scrub_credentials(f"{type(exc).__name__}: {str(exc)[:140]}")}
        finally:
            if pg is not None:
                pg.close()
            if b is not None:
                b.close()
    return out


if __name__ == "__main__":
    import argparse
    import json

    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Unified Windows anti-detect browser layer")
    ap.add_argument("cmd", choices=["engines", "selftest", "probe", "chrome", "audit", "matrix", "tls-probe"])
    ap.add_argument("--engine", default="best")
    ap.add_argument("--proxy", default=os.environ.get("BL_PROXY") or None)
    ap.add_argument("--url", default="https://example.com/")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--private", action="store_true", help="allow private/loopback URLs explicitly")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    if a.cmd == "engines":
        mods = {
            "best": "patchright",
            "fingerprint-chromium": "patchright",
            "cloakbrowser": "cloakbrowser",
            "patchright": "patchright",
            "camoufox": "camoufox",
            "pydoll": "pydoll",
            "zendriver": "zendriver",
            "cdp": "patchright",
        }
        cb_ready, cb_reason, cb_info = _cloakbrowser_ready()
        report = {}
        for e in ENGINES:
            ok = True
            err = ""
            try:
                __import__(mods[e])
            except Exception as exc:
                ok = False
                err = f"{type(exc).__name__}: {exc}"
            extra: dict[str, Any] = {}
            if e == "best":
                fp = _find_fpchromium()
                extra["primary"] = "cloakbrowser" if cb_ready else "fingerprint-chromium"
                extra["cloakbrowser_ready"] = cb_ready
                extra["binary"] = (cb_info.get("binary_path") if cb_ready else fp) or "missing"
                extra["fallback"] = fp or "missing"
            elif e == "fingerprint-chromium":
                fp = _find_fpchromium()
                extra["binary"] = fp or "missing"
                if not fp:
                    ok = False
                    err = err or "fingerprint-chromium binary missing"
            elif e == "cloakbrowser" and ok:
                extra["installed"] = bool(cb_info.get("installed"))
                extra["license_configured"] = bool(cb_info.get("license_configured"))
                extra["cache_dir"] = cb_info.get("root_cache_dir") or str(BROWSERS_DIR / "cloakbrowser")
                extra["binary"] = cb_info.get("binary_path") or "missing"
                if not cb_ready:
                    ok = False
                    err = cb_reason
            elif e in ("pydoll", "zendriver") and ok:
                ch = _find_chrome()
                if not ch:
                    ok = False
                    err = "chrome/chromium executable missing"
            elif e == "camoufox":
                try:
                    import camoufox.pkgman as _cm
                    cpath = _cm.camoufox_path()
                    extra["path"] = str(cpath)
                    if not pathlib.Path(cpath).exists():
                        ok = False
                        err = "camoufox binary path missing (run python -m camoufox fetch)"
                except Exception as exc:
                    ok = False
                    err = f"{type(exc).__name__}: {exc}"
            report[e] = {"ok": ok, "error": err, **extra}
        payload = {
            "engines": report,
            "chrome": _find_chrome() or "missing",
            "win_fonts_detected": _ensure_win_fonts(),
            "profile_root": str(PROFILE_ROOT),
        }
        if a.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for e, info in report.items():
                mark = "OK" if info["ok"] else f"ERR ({info['error']})"
                extra_txt = f" [primary={info['primary']}]" if e == "best" and info.get("primary") else ""
                print(f"  {e:22s} : {mark}{extra_txt}  {info.get('binary', info.get('path', ''))}")
            print("  chrome                 :", payload["chrome"])
            print("  win_fonts              :", payload["win_fonts_detected"])
            print("  profile_root           :", payload["profile_root"])
    elif a.cmd == "tls-probe":
        print(json.dumps(http_tls_probe(a.url, proxy=a.proxy, allow_private=a.private), ensure_ascii=False, indent=2))
    elif a.cmd == "selftest":
        print(json.dumps(selftest(a.proxy), ensure_ascii=False, indent=2))
    elif a.cmd == "probe":
        safe_url, _ = validate_public_url(a.url, allow_private=a.private)
        b = launch(a.engine, proxy=a.proxy, headless=a.headless)
        try:
            pg = b.new_page()
            try:
                install_playwright_route_guard(pg, allow_private=a.private)
                pg.goto(safe_url, wait_until="domcontentloaded", timeout=60000)
                pg.wait_for_timeout(2000)
                validate_public_url(str(pg.url or safe_url), allow_private=a.private)
                print(json.dumps({
                    "engine": a.engine,
                    "resolved_engine": b.engine,
                    "title": pg.title(),
                    "url": pg.url,
                    "webdriver": pg.evaluate("() => navigator.webdriver"),
                }, ensure_ascii=False, indent=2))
            finally:
                pg.close()
        finally:
            b.close()
    elif a.cmd == "audit":
        safe_url, _ = validate_public_url(a.url, allow_private=a.private)
        b = launch(a.engine, proxy=a.proxy, headless=a.headless, profile=f"audit-{a.engine}", fresh=True)
        try:
            pg = b.new_page()
            try:
                install_playwright_route_guard(pg, allow_private=a.private)
                pg.goto(safe_url, wait_until="domcontentloaded", timeout=70000)
                pg.wait_for_timeout(2500)
                validate_public_url(str(pg.url or safe_url), allow_private=a.private)
                rep = consistency_report(pg)
                if a.json:
                    print(json.dumps({
                        "engine": a.engine,
                        "resolved_engine": b.engine,
                        "url": safe_url,
                        **rep,
                    }, ensure_ascii=False, indent=2))
                else:
                    v = rep.get("_verdict") or {}
                    eng_label = a.engine if b.engine == a.engine else f"{a.engine} -> {b.engine}"
                    print(f"引擎: {eng_label}   URL: {safe_url}")
                    for k in ("ua", "platform", "webdriver", "langs", "tz", "hw", "gpu", "screen", "plugins", "touch", "webglVendor"):
                        if k in rep:
                            print(f"  {k:14s}: {str(rep[k])[:88]}")
                    print(f"  windows字体   : {v.get('windows_fonts_found')}")
                    print(f"  GPU软件渲染   : {v.get('gpu_software')}")
                    print(f"  ★ 一致性判定  : {'✅ 通过' if v.get('ok') else '⚠️ 有问题'}")
                    for it in (v.get("issues") or []):
                        print(f"      - {it}")
            finally:
                pg.close()
        finally:
            b.close()
    elif a.cmd == "matrix":
        safe_url, _ = validate_public_url(a.url, allow_private=a.private)
        out = {}
        for eng in ("best", "patchright", "camoufox", "cloakbrowser"):
            b = None
            pg = None
            try:
                b = launch(eng, proxy=a.proxy, headless=True, profile=f"mx-{eng}", fresh=True)
                pg = b.new_page()
                install_playwright_route_guard(pg, allow_private=a.private)
                pg.goto(safe_url, wait_until="domcontentloaded", timeout=70000)
                pg.wait_for_timeout(2500)
                validate_public_url(str(pg.url or safe_url), allow_private=a.private)
                out[eng] = consistency_report(pg)
            except Exception as exc:
                out[eng] = {"error": scrub_credentials(f"{type(exc).__name__}: {str(exc)[:140]}")}
            finally:
                if pg is not None:
                    pg.close()
                if b is not None:
                    b.close()
        out_path = pathlib.Path(tempfile.gettempdir()) / "browser-matrix.json"
        out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"matrix_file": str(out_path), "engines": {k: (v.get("_verdict") or v) for k, v in out.items()}}, ensure_ascii=False, indent=2))
    elif a.cmd == "chrome":
        b = connect()
        try:
            print("Connected 9222, pages:", len(b.pages()))
        finally:
            b.close()
