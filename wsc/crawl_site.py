"""Deep site mapping, RAM-bounded batch crawling, and deep crawling powered by `Crawl4AI` (`AsyncUrlSeeder`, `MemoryAdaptiveDispatcher`, `BM25ContentFilter`, `FilterChain`, `CacheMode`)."""

from __future__ import annotations

import urllib.parse
from typing import Any

from wsc.config import is_module_enabled
from wsc.fetch import Page, fetch, html_to_md, run_async
from wsc.memory import MemoryStore
from wsc.net_guard import NetGuardError, is_safe_subresource_url, scrub_credentials, validate_public_url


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
    """Firecrawl `/map` equivalent powered by Crawl4AI `AsyncUrlSeeder` (sitemaps + Common Crawl + BM25 scoring, 0 browser launch)."""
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


def crawl_batch(
    urls: list[str],
    *,
    query: str = "",
    max_concurrency: int = 6,
    memory_threshold: float = 75.0,
    use_cache: bool = True,
    ingest_memory: bool = False,
    private: bool = False,
) -> dict[str, Any]:
    """RAM-bounded parallel batch crawl using Crawl4AI `MemoryAdaptiveDispatcher` + streaming `arun_many` (prevents Chromium OOM)."""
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
        from crawl4ai import AsyncWebCrawler, BM25ContentFilter, BrowserConfig, CacheMode, CrawlerRunConfig, MemoryAdaptiveDispatcher
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        bcfg = BrowserConfig(headless=True, chrome_channel="chrome", channel="chrome", memory_saving_mode=True, text_mode=True, verbose=False)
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
            if not private and hasattr(crawler.crawler_strategy, "set_hook"):
                async def _before_goto(page: Any, context: Any, url: str = "", **kw: Any) -> Any:
                    await page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                    return page

                crawler.crawler_strategy.set_hook("before_goto", _before_goto)
            stream = await crawler.arun_many(urls=clean_urls, config=rcfg, dispatcher=dispatcher)
            if hasattr(stream, "__aiter__"):
                async for item in stream:
                    out.append(item)
            elif isinstance(stream, list):
                out.extend(stream)
        return out

    raw_results = run_async(_run_many())
    return _format_crawl4ai_results(raw_results, engine="crawl4ai:arun_many", ingest_memory=ingest_memory, private=private)


def _format_crawl4ai_results(
    raw_results: list[Any],
    *,
    engine: str,
    ingest_memory: bool,
    private: bool,
) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    mem = MemoryStore() if ingest_memory else None
    ingested_any = False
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
        pg = Page(
            url=u,
            status=int(getattr(r, "status_code", 200) or 200),
            engine=engine,
            title=title,
            markdown=md,
            text=md,
            links=links,
            error="" if getattr(r, "success", True) else str(getattr(r, "error_message", ""))[:200],
        )
        if mem and pg.ok():
            mem.ingest(url=pg.url, title=pg.title, markdown=pg.markdown, build_fts=False)
            ingested_any = True
        pages.append(pg.to_dict())
    if mem and ingested_any:
        mem.rebuild_indexes()
    return {"ok": True, "engine": engine, "count": len(pages), "pages": pages}


def crawl_site(
    start_url: str,
    *,
    max_depth: int = 2,
    max_pages: int = 20,
    query: str = "",
    url_patterns: list[str] | None = None,
    include_external: bool = False,
    ingest_memory: bool = False,
    check_llms_txt: bool = True,
    use_cache: bool = True,
    private: bool = False,
) -> dict[str, Any]:
    """Deep-crawl a site: checks `/llms.txt` fast-path first, then Crawl4AI deep strategies with `FilterChain` + `BM25ContentFilter` + `CacheMode`."""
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
        cand = fetch(llms_url, engine="http", timeout=6.0, private=private)
        if cand.ok() and "#" in cand.markdown and len(cand.markdown) >= 40:
            llms_txt = cand.markdown[:12000]

    async def _run() -> list[Any]:
        from crawl4ai import AsyncWebCrawler, BM25ContentFilter, BrowserConfig, CacheMode, CrawlerRunConfig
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

        bcfg = BrowserConfig(headless=True, chrome_channel="chrome", channel="chrome", memory_saving_mode=True, text_mode=True, verbose=False)
        rcfg = CrawlerRunConfig(
            deep_crawl_strategy=strategy,
            markdown_generator=DefaultMarkdownGenerator(content_filter=cfilter),
            cache_mode=CacheMode.ENABLED if use_cache else CacheMode.BYPASS,
            verbose=False,
        )
        async with AsyncWebCrawler(config=bcfg) as crawler:
            if not private and hasattr(crawler.crawler_strategy, "set_hook"):
                async def _before_goto(page: Any, context: Any, url: str = "", **kw: Any) -> Any:
                    await page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                    return page

                crawler.crawler_strategy.set_hook("before_goto", _before_goto)
            res = await crawler.arun(url=clean_url, config=rcfg)
            return res if isinstance(res, list) else [res]

    raw_results = run_async(_run())
    formatted = _format_crawl4ai_results(raw_results, engine="crawl4ai:deep", ingest_memory=ingest_memory, private=private)
    return {
        **formatted,
        "start_url": clean_url,
        "strategy": "best_first+bm25" if query.strip() else "bfs+pruning",
        "llms_txt_found": bool(llms_txt),
        "llms_txt_preview": llms_txt[:1000] if llms_txt else "",
    }
