"""Bridge engine delegating to Layer 3 browser-layer (`best` = cloakbrowser primary -> fp-chromium fallback)."""

from __future__ import annotations

import os
import shutil
import threading
import time
import urllib.parse
import uuid

from core.net_guard import NetGuardError, install_playwright_route_guard, scrub_credentials, validate_public_url
from ..models import Page, extract_links, parse_cookies, to_markdown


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
    browser_engine: str = "best",
    **_kw,
) -> Page:
    t0 = time.time()
    p = Page(url=url, engine="browser")
    try:
        url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    try:
        from browser.browser_layer import launch

        explicit_profile = _kw.get("profile")
        is_ephemeral = explicit_profile is None
        prof_name = explicit_profile or f"crawl-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"
        prof_fresh = bool(_kw.get("fresh", is_ephemeral))
        b = launch(browser_engine, proxy=proxy, headless=True, profile=prof_name, fresh=prof_fresh)
        pdir = b.extra.get("_profile_dir") if is_ephemeral else None
        try:
            ctx = b._ctx()
            if headers and hasattr(ctx, "set_extra_http_headers"):
                ctx.set_extra_http_headers(headers)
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
                if pw_ck and hasattr(ctx, "add_cookies"):
                    ctx.add_cookies(pw_ck)
            pg = b.new_page()
            try:
                if not install_playwright_route_guard(pg, allow_private=private):
                    raise NetGuardError("Browser engine lacks pre-request route guard", state="rejected")
                resp = pg.goto(url, timeout=int(timeout) * 1000, wait_until="domcontentloaded")
                pg.wait_for_timeout(int(float(wait) * 1000) if wait else 1200)
                final_url = str(pg.url or url)
                validate_public_url(final_url, allow_private=private)
                p.status = int(resp.status) if resp is not None else 200
                p.html = pg.content()
                p.title = pg.title()
                p.markdown, p.text = to_markdown(p.html, final_url)
                p.links = extract_links(p.html, final_url)
                p.meta["final_url"] = final_url
                p.meta["browser_engine"] = b.engine
                if screenshot and hasattr(pg, "screenshot"):
                    pg.screenshot(path=screenshot, full_page=True)
            finally:
                pg.close()
        finally:
            b.close()
            if pdir:
                shutil.rmtree(pdir, ignore_errors=True)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0
    return p
