"""Scrapling 0.5.2 engine (Fetcher + StealthyFetcher with Cloudflare solve support)."""

from __future__ import annotations

import time
import urllib.parse

from core.env import ensure_playwright_env, find_chrome
from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from ..models import Page, extract_links, html_title, to_markdown


def _parse_pw_cookies(cookies, url: str) -> list[dict] | None:
    if not cookies:
        return None
    if isinstance(cookies, str):
        pairs = []
        for part in cookies.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip():
                    pairs.append({"name": k.strip(), "value": v.strip()})
        cookies = pairs
    parsed = urllib.parse.urlsplit(url)
    origin = f"{parsed.scheme}://{parsed.netloc}/"
    out = []
    for c in cookies:
        d = dict(c)
        if not d.get("domain"):
            d.pop("domain", None)
            d.pop("path", None)
            d["url"] = origin
        out.append(d)
    return out or None


def run(
    url: str,
    *,
    timeout: int = 60,
    wait: str | float | None = None,
    proxy: str | None = None,
    stealth: bool = False,
    headers: dict[str, str] | None = None,
    cookies=None,
    private: bool = False,
    solve_cloudflare: bool = False,
    **_kw,
) -> Page:
    t0 = time.time()
    p = Page(url=url, engine="stealth" if (stealth or solve_cloudflare) else "scrapling")
    try:
        url, _ips = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    try:
        ensure_playwright_env()
        from scrapling.fetchers import StealthyFetcher

        kw: dict = {
            "headless": True,
            "network_idle": True,
            "timeout": int(timeout) * 1000,
            "wait": int(float(wait) * 1000) if wait else 600,
            "block_webrtc": True,
            "solve_cloudflare": bool(stealth or solve_cloudflare),
        }
        if find_chrome():
            kw["real_chrome"] = True
        if proxy:
            kw["proxy"] = proxy
        if headers:
            kw["extra_headers"] = headers
        ck = _parse_pw_cookies(cookies, url)
        if ck:
            kw["cookies"] = ck

        resp = StealthyFetcher.fetch(url, **kw)
        p.status = int(getattr(resp, "status", 200) or 200)
        final_url = str(getattr(resp, "url", url) or url)
        # Re-check final navigated origin after browser fetch
        try:
            validate_public_url(final_url, allow_private=private)
        except NetGuardError as exc:
            p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
            p.elapsed = time.time() - t0
            return p

        html_body = (
            getattr(resp, "html_content", None)
            or getattr(resp, "text", None)
            or ""
        )
        if not html_body and hasattr(resp, "body") and isinstance(resp.body, (bytes, bytearray)):
            html_body = resp.body.decode("utf-8", "replace")
        p.html = str(html_body)
        p.title = html_title(p.html)
        p.markdown, p.text = to_markdown(p.html, final_url)
        p.links = extract_links(p.html, final_url)
        p.meta["final_url"] = final_url
        if p.status >= 400 and not p.markdown:
            p.error = f"HTTP {p.status}"
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0
    return p
