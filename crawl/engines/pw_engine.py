"""Playwright + native Windows Chrome/Edge/Chromium engine (cookies, headers, screenshots)."""

from __future__ import annotations

import time
import urllib.parse

from core.env import ensure_playwright_env, find_chrome
from core.net_guard import NetGuardError, install_playwright_route_guard, scrub_credentials, validate_public_url
from ..models import Page, UA_DEFAULT, extract_links, parse_cookies, to_markdown


def _pw_cookies(cookies, url: str) -> list[dict]:
    p = urllib.parse.urlsplit(url)
    origin = f"{p.scheme}://{p.netloc}/"
    out = []
    for c in cookies or []:
        c = dict(c)
        if not c.get("domain"):
            c.pop("domain", None)
            c.pop("path", None)
            c["url"] = origin
        out.append(c)
    return out


def run(
    url: str,
    *,
    timeout: int = 60,
    wait: str | float | None = None,
    proxy: str | None = None,
    screenshot: str | None = None,
    cookies=None,
    headers: dict[str, str] | None = None,
    private: bool = False,
    **_kw,
) -> Page:
    t0 = time.time()
    p = Page(url=url, engine="pw")
    try:
        url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    try:
        ensure_playwright_env()
        from playwright.sync_api import sync_playwright

        ck = parse_cookies(cookies) if isinstance(cookies, str) else cookies
        with sync_playwright() as pw:
            kw: dict = {"headless": True}
            if os_is_posix := (__import__("os").name != "nt"):
                kw["args"] = ["--no-sandbox"]
            if proxy:
                kw["proxy"] = {"server": proxy}
            chrome_exe = find_chrome()
            if chrome_exe:
                kw["executable_path"] = chrome_exe
            b = pw.chromium.launch(**kw)
            try:
                ctx = b.new_context(
                    user_agent=UA_DEFAULT,
                    locale="zh-CN",
                    viewport={"width": 1440, "height": 900},
                    extra_http_headers=headers or None,
                )
                if ck:
                    ctx.add_cookies(_pw_cookies(ck, url))
                pg = ctx.new_page()
                if not install_playwright_route_guard(pg, allow_private=private):
                    raise NetGuardError("Browser engine lacks pre-request route guard", state="rejected")
                resp = pg.goto(url, timeout=int(timeout) * 1000, wait_until="domcontentloaded")
                pg.wait_for_timeout(int(float(wait) * 1000) if wait else 1200)
                final_url = str(pg.url or url)
                validate_public_url(final_url, allow_private=private)
                p.status = int(resp.status) if resp is not None else 200
                p.record_content_signals(getattr(resp, "headers", None))
                p.html = pg.content()
                p.title = pg.title()
                p.markdown, p.text = to_markdown(p.html, final_url)
                p.links = extract_links(p.html, final_url)
                p.meta["final_url"] = final_url
                if screenshot:
                    pg.screenshot(path=screenshot, full_page=True)
            finally:
                b.close()
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0
    return p
