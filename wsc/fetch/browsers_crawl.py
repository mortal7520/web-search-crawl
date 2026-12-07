"""L2 Crawl4AI adapter (`AsyncWebCrawler`, `AsyncUrlSeeder`, `MemoryAdaptiveDispatcher`, `FilterChain`, `BM25ContentFilter`, `TableExtraction`) — pure L2 fetch-only, D:-resident cache, `ignore_https_errors=False`, non-blocking deduplicated SSRF route hooks."""

from __future__ import annotations

import time
import urllib.parse
import weakref
from typing import Any

from wsc.fetch.distill import html_to_md
from wsc.fetch.http import fetch_http
from wsc.kernel.config import find_chrome, run_async
from wsc.kernel.models import Page
from wsc.kernel.net_guard import NetGuardError, async_is_safe_subresource_url, scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled


def _make_browser_config(*, proxy: str | None = None) -> Any:
    from crawl4ai import BrowserConfig

    chan = "chrome" if find_chrome() else "chromium"
    kw: dict[str, Any] = {
        "headless": True,
        "chrome_channel": chan,
        "channel": chan,
        "memory_saving_mode": True,
        "text_mode": True,
        "ignore_https_errors": False,
        "verbose": False,
    }
    if proxy:
        kw["proxy"] = proxy
    return BrowserConfig(**kw)


def _attach_ssrf_hook(crawler: Any, *, private: bool) -> None:
    if private:
        return
    if not hasattr(crawler.crawler_strategy, "set_hook"):
        raise NetGuardError("crawl4ai crawler_strategy.set_hook unavailable (fail-closed)", state="network_policy_rejected")
    guarded_pages: weakref.WeakSet[Any] = weakref.WeakSet()

    async def _before_goto(page: Any, context: Any, url: str = "", **kw: Any) -> Any:
        if page not in guarded_pages:
            guarded_pages.add(page)
            if not hasattr(page, "route"):
                raise NetGuardError("crawl4ai page.route unavailable (fail-closed)", state="network_policy_rejected")

            async def _route_handler(rt: Any) -> None:
                if await async_is_safe_subresource_url(rt.request.url, allow_private=False):
                    await rt.continue_()
                else:
                    await rt.abort("blockedbyclient")

            await page.route("**/*", _route_handler)
            if hasattr(page, "route_web_socket"):
                async def _ws_handler(ws: Any) -> None:
                    if await async_is_safe_subresource_url(ws.url, allow_private=False):
                        ws.connect_to_server()
                    else:
                        await ws.close(code=1008, reason="blockedbyclient")

                await page.route_web_socket("**/*", _ws_handler)
        return page

    crawler.crawler_strategy.set_hook("before_goto", _before_goto)


def fetch_crawl4ai(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="crawl4ai")
    if not is_module_enabled("browser_crawl4ai"):
        p.error = "detached: browser_crawl4ai disabled"
        return p
    if headers:
        p.error = "rejected: crawl4ai browser mode does not forward arbitrary caller headers"
        return p

    async def _run() -> Any:
        from crawl4ai import AsyncWebCrawler, CrawlerRunConfig
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        bcfg = _make_browser_config(proxy=proxy)
        md_gen = DefaultMarkdownGenerator(content_filter=PruningContentFilter())
        rcfg = CrawlerRunConfig(page_timeout=int(timeout * 1000), markdown_generator=md_gen, verbose=False)
        async with AsyncWebCrawler(config=bcfg) as crawler:
            _attach_ssrf_hook(crawler, private=private)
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
            p.title, fallback_md, p.links = html_to_md(p.html, final_url)
            if not p.markdown:
                p.markdown = fallback_md
                p.text = fallback_md
            tables = getattr(res, "tables", None)
            if tables:
                p.meta["tables_count"] = len(tables)
        if p.status >= 400 and not p.error:
            p.error = f"HTTP {p.status}"
    except Exception as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def map_site(
    domain_or_url: str,
    *,
    source: str = "sitemap+cc",
    pattern: str = "*",
    query: str = "",
    max_urls: int = 100,
    extract_head: bool = False,
    private: bool = False,
) -> dict[str, Any]:
    """Firecrawl `/map` equivalent powered by Crawl4AI `AsyncUrlSeeder` (sitemap + Common Crawl + BM25, 0 browser)."""
    if not is_module_enabled("browser_crawl4ai"):
        return {"ok": False, "error": "detached: browser_crawl4ai disabled", "urls": []}
    raw = domain_or_url.strip()
    probe_url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
    try:
        clean_url, _ = validate_public_url(probe_url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "urls": []}
    domain = urllib.parse.urlsplit(clean_url).netloc.lower()

    async def _seed() -> list[dict[str, Any]]:
        from crawl4ai import AsyncUrlSeeder, SeedingConfig

        cfg = SeedingConfig(
            source=source,
            pattern=pattern or "*",
            extract_head=bool(extract_head or query.strip()),
            max_urls=max(1, min(int(max_urls), 500)),
            hits_per_sec=5,
            query=query.strip() or None,
            scoring_method="bm25",
            filter_nonsense_urls=True,
            verbose=False,
        )
        async with AsyncUrlSeeder() as seeder:
            return list(await seeder.urls(domain, cfg))

    try:
        rows = run_async(_seed())
        safe_rows = []
        for r in rows:
            u = str(r.get("url") or "") if isinstance(r, dict) else str(r)
            try:
                validate_public_url(u, allow_private=private, resolve_dns=False)
            except NetGuardError:
                continue
            safe_rows.append(r if isinstance(r, dict) else {"url": u})
        return {
            "ok": True,
            "engine": "crawl4ai:AsyncUrlSeeder",
            "domain": domain,
            "source": source,
            "count": len(safe_rows),
            "urls": safe_rows[: max(1, int(max_urls))],
        }
    except Exception as exc:
        return {"ok": False, "engine": "crawl4ai:AsyncUrlSeeder", "domain": domain, "error": scrub_credentials(str(exc)), "urls": []}


def _format_results(raw_results: list[Any], *, engine: str, private: bool) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    for r in raw_results:
        u = str(getattr(r, "url", "") or "")
        try:
            validate_public_url(u, allow_private=private, resolve_dns=True)
        except NetGuardError:
            continue
        html = str(getattr(r, "html", "") or "")
        md_obj = getattr(r, "markdown", "")
        md = str(getattr(md_obj, "fit_markdown", "") or getattr(md_obj, "raw_markdown", "") or md_obj or "").strip()
        title, fallback_md, links = html_to_md(html, u)
        if not md:
            md = fallback_md
        st = int(getattr(r, "status_code", 200) or 200)
        err = "" if getattr(r, "success", True) else str(getattr(r, "error_message", ""))[:200]
        if not err and st >= 400:
            err = f"HTTP {st}"
        pg = Page(url=u, status=st, engine=engine, title=title, markdown=md, text=md, links=links, error=err)
        if tables := getattr(r, "tables", None):
            pg.meta["tables"] = tables[:10]
        pages.append(pg.to_dict())
    return {"ok": True, "engine": engine, "count": len(pages), "pages": pages}


def crawl_batch_pages(
    urls: list[str],
    *,
    query: str = "",
    max_concurrency: int = 6,
    memory_threshold: float = 75.0,
    use_cache: bool = True,
    proxy: str | None = None,
    private: bool = False,
) -> dict[str, Any]:
    """RAM-bounded parallel batch crawl using Crawl4AI `MemoryAdaptiveDispatcher` (pure L2, no store import)."""
    if not is_module_enabled("browser_crawl4ai"):
        return {"ok": False, "error": "detached: browser_crawl4ai disabled", "pages": []}
    clean_urls: list[str] = []
    for u in urls:
        try:
            cu, _ = validate_public_url(u, allow_private=private)
            clean_urls.append(cu)
        except NetGuardError:
            continue
    if not clean_urls:
        return {"ok": False, "error": "no valid public URLs", "pages": []}

    async def _run_many() -> list[Any]:
        from crawl4ai import AsyncWebCrawler, BM25ContentFilter, CacheMode, CrawlerRunConfig, MemoryAdaptiveDispatcher
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        bcfg = _make_browser_config(proxy=proxy)
        cfilter = BM25ContentFilter(user_query=query.strip()) if query.strip() else PruningContentFilter(threshold=0.48)
        rcfg = CrawlerRunConfig(
            markdown_generator=DefaultMarkdownGenerator(content_filter=cfilter),
            cache_mode=CacheMode.ENABLED if use_cache else CacheMode.BYPASS,
            stream=True,
            verbose=False,
        )
        dispatcher = MemoryAdaptiveDispatcher(
            memory_threshold_percent=float(memory_threshold),
            max_session_permit=max(1, min(int(max_concurrency), 12)),
        )
        out: list[Any] = []
        async with AsyncWebCrawler(config=bcfg) as crawler:
            _attach_ssrf_hook(crawler, private=private)
            stream = await crawler.arun_many(urls=clean_urls, config=rcfg, dispatcher=dispatcher)
            if hasattr(stream, "__aiter__"):
                async for item in stream:
                    out.append(item)
            elif isinstance(stream, list):
                out.extend(stream)
        return out

    return _format_results(run_async(_run_many()), engine="crawl4ai:arun_many", private=private)


def crawl_site_pages(
    start_url: str,
    *,
    max_depth: int = 2,
    max_pages: int = 20,
    query: str = "",
    url_patterns: list[str] | None = None,
    include_external: bool = False,
    check_llms_txt: bool = True,
    use_cache: bool = True,
    proxy: str | None = None,
    private: bool = False,
) -> dict[str, Any]:
    """Deep-crawl a site via Crawl4AI BFS / Best-First + `FilterChain` + `BM25ContentFilter` (pure L2, no store import)."""
    if not is_module_enabled("browser_crawl4ai"):
        return {"ok": False, "error": "detached: browser_crawl4ai disabled", "pages": []}
    try:
        clean_url, _ = validate_public_url(start_url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "pages": []}

    sp = urllib.parse.urlsplit(clean_url)
    llms_txt = ""
    if check_llms_txt:
        llms_url = f"{sp.scheme}://{sp.netloc}/llms.txt"
        cand = fetch_http(llms_url, timeout=6.0, proxy=proxy, private=private, use_cache=use_cache, follow_alt_md=False)
        if cand.ok() and "#" in cand.markdown and len(cand.markdown) >= 40:
            llms_txt = cand.markdown[:12000]

    async def _run() -> list[Any]:
        from crawl4ai import AsyncWebCrawler, BM25ContentFilter, CacheMode, CrawlerRunConfig
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.deep_crawling import BFSDeepCrawlStrategy, BestFirstCrawlingStrategy
        from crawl4ai.deep_crawling.filters import ContentTypeFilter, DomainFilter, FilterChain, URLPatternFilter
        from crawl4ai.deep_crawling.scorers import KeywordRelevanceScorer
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        filters: list[Any] = [ContentTypeFilter(allowed_types=["text/html"])]
        if not include_external and sp.hostname:
            filters.append(DomainFilter(allowed_domains=[sp.hostname]))
        if url_patterns:
            filters.append(URLPatternFilter(patterns=list(url_patterns)))
        fchain = FilterChain(filters)

        if query.strip():
            scorer = KeywordRelevanceScorer(keywords=[w for w in query.split() if len(w) >= 2], weight=0.7)
            strategy = BestFirstCrawlingStrategy(
                max_depth=max(0, int(max_depth)),
                include_external=bool(include_external),
                max_pages=max(1, min(int(max_pages), 200)),
                url_scorer=scorer,
                filter_chain=fchain,
            )
            cfilter: Any = BM25ContentFilter(user_query=query.strip())
        else:
            strategy = BFSDeepCrawlStrategy(
                max_depth=max(0, int(max_depth)),
                include_external=bool(include_external),
                max_pages=max(1, min(int(max_pages), 200)),
                filter_chain=fchain,
            )
            cfilter = PruningContentFilter(threshold=0.48)

        bcfg = _make_browser_config(proxy=proxy)
        rcfg = CrawlerRunConfig(
            deep_crawl_strategy=strategy,
            markdown_generator=DefaultMarkdownGenerator(content_filter=cfilter),
            cache_mode=CacheMode.ENABLED if use_cache else CacheMode.BYPASS,
            verbose=False,
        )
        async with AsyncWebCrawler(config=bcfg) as crawler:
            _attach_ssrf_hook(crawler, private=private)
            res = await crawler.arun(url=clean_url, config=rcfg)
            return res if isinstance(res, list) else [res]

    formatted = _format_results(run_async(_run()), engine="crawl4ai:deep", private=private)
    return {
        **formatted,
        "start_url": clean_url,
        "strategy": "best_first+bm25" if query.strip() else "bfs+pruning",
        "llms_txt_found": bool(llms_txt),
        "llms_txt_preview": llms_txt[:1000] if llms_txt else "",
    }
