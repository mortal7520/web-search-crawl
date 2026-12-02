"""Crawl4AI 0.9.6 engine (isolated asyncio safe)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import re
import time
import urllib.parse

from core.env import ensure_playwright_env, find_chrome
from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from ..models import Page, extract_links, html_title, parse_cookies, to_markdown


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def run(
    url: str,
    *,
    timeout: int = 60,
    css: str | None = None,
    wait: str | float | None = None,
    proxy: str | None = None,
    screenshot: str | None = None,
    browser: str = "chromium",
    cookies=None,
    headers: dict[str, str] | None = None,
    private: bool = False,
    query: str | None = None,
    **_kw,
) -> Page:
    t0 = time.time()
    p = Page(url=url, engine="c4ai")
    try:
        url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    try:
        ensure_playwright_env()
        os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
        try:
            from crawl4ai.content_filter_strategy import BM25ContentFilter, PruningContentFilter
            from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator
        except Exception:
            BM25ContentFilter = None  # type: ignore[assignment]
            PruningContentFilter = None  # type: ignore[assignment]
            DefaultMarkdownGenerator = None  # type: ignore[assignment]

        ck = parse_cookies(cookies) if isinstance(cookies, str) else cookies
        if ck:
            parsed_u = urllib.parse.urlsplit(url)
            origin = f"{parsed_u.scheme}://{parsed_u.netloc}/"
            norm_ck = []
            for item in ck:
                d = dict(item)
                if not d.get("domain"):
                    d.pop("domain", None)
                    d.pop("path", None)
                    d["url"] = origin
                norm_ck.append(d)
            ck = norm_ck

        async def _go():
            bkw: dict = {"headless": True, "verbose": False}
            if browser:
                bkw["browser_type"] = browser
            if (not browser or browser == "chromium") and find_chrome():
                bkw["chrome_channel"] = "chrome"
                bkw["channel"] = "chrome"
            if proxy:
                bkw["proxy"] = proxy
            if ck:
                bkw["cookies"] = ck
            if headers:
                bkw["headers"] = headers
            run_kw: dict = {
                "cache_mode": CacheMode.BYPASS,
                "page_timeout": int(timeout * 1000),
                "css_selector": css or None,
                "screenshot": bool(screenshot),
                "verbose": False,
            }
            if DefaultMarkdownGenerator is not None:
                if query and BM25ContentFilter is not None:
                    run_kw["markdown_generator"] = DefaultMarkdownGenerator(
                        content_filter=BM25ContentFilter(user_query=str(query), bm25_threshold=1.0)
                    )
                elif PruningContentFilter is not None:
                    run_kw["markdown_generator"] = DefaultMarkdownGenerator(
                        content_filter=PruningContentFilter(threshold=0.45, threshold_type="dynamic")
                    )
            if wait is not None:
                try:
                    wait_sec = float(wait)
                    run_kw["delay_before_return_html"] = max(0.0, wait_sec)
                except (TypeError, ValueError):
                    run_kw["wait_for"] = str(wait)
            cfg = CrawlerRunConfig(**run_kw)
            async with AsyncWebCrawler(config=BrowserConfig(**bkw)) as crawler:
                return await crawler.arun(url, config=cfg)

        res = _run_async(_go())
        if screenshot:
            shot = getattr(res, "screenshot", None)
            if isinstance(shot, str) and shot.strip():
                try:
                    import base64
                    from pathlib import Path
                    raw_shot = base64.b64decode(shot.strip(), validate=True)
                    if len(raw_shot) <= 16 * 1024 * 1024:
                        shot_path = Path(screenshot)
                        shot_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp_shot = shot_path.with_name(f".{shot_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
                        try:
                            with open(tmp_shot, "wb") as sf:
                                sf.write(raw_shot)
                                sf.flush()
                                os.fsync(sf.fileno())
                            os.replace(tmp_shot, shot_path)
                        finally:
                            try:
                                if tmp_shot.exists():
                                    tmp_shot.unlink()
                            except OSError:
                                pass
                except Exception as exc:
                    p.meta["screenshot_error"] = f"{type(exc).__name__}: {exc}"
        p.status = 200 if getattr(res, "success", False) else 0
        final_url = str(getattr(res, "redirected_url", None) or getattr(res, "url", None) or url)
        validate_public_url(final_url, allow_private=private)

        p.html = getattr(res, "html", None) or ""
        md_obj = getattr(res, "markdown", None) or ""
        if not isinstance(md_obj, str):
            fit_md = getattr(md_obj, "fit_markdown", None) or ""
            raw_md = getattr(md_obj, "raw_markdown", None) or ""
            md_obj = str(fit_md if len(str(fit_md).strip()) >= 80 else (raw_md or md_obj))
        p.title = (getattr(res, "metadata", None) or {}).get("title", "") or html_title(p.html)
        if p.html:
            clean_md, clean_txt = to_markdown(p.html, final_url, query=query)
            p.markdown = clean_md if len(clean_md) >= 80 else md_obj
            p.text = clean_txt or re.sub(r"[#*`>\[\]()!]", " ", p.markdown)
            p.links = extract_links(p.html, final_url)
        else:
            p.markdown = md_obj
            p.text = re.sub(r"[#*`>\[\]()!]", " ", md_obj)
        p.meta["final_url"] = final_url
        if not getattr(res, "success", False):
            p.error = str(getattr(res, "error_message", "crawl4ai failed"))[:300]
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0
    return p
