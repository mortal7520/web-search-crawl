"""L2 Crawl4AI adapter (`AsyncWebCrawler`, `AsyncUrlSeeder`, `MemoryAdaptiveDispatcher`, `FilterChain`, `BM25ContentFilter`, `TableExtraction`) — pure L2 fetch-only, D:-resident cache, `ignore_https_errors=False`, non-blocking deduplicated SSRF route hooks."""

from __future__ import annotations

import asyncio
import fnmatch
import time
import urllib.parse
import weakref
from collections import defaultdict, deque
from typing import Any

from wsc.fetch.batch import Batch, page_row, summarize
from wsc.fetch.crawl_cache import cache_mode, cache_root
from wsc.fetch.distill import html_to_md, parse_content_signals
from wsc.fetch.http import discover_llms_txt, fetch_http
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


def _response_status(result: Any) -> int:
    final = getattr(result, "redirected_status_code", None)
    return int(final if final is not None else getattr(result, "status_code", None) or 0)


def _extract_page(p: Page, result: Any) -> None:
    p.html = str(getattr(result, "html", "") or "")
    md = getattr(result, "markdown", None)
    # An empty structured result must never turn into the object's repr.
    for candidate in (getattr(md, "fit_markdown", None), getattr(md, "raw_markdown", None), md):
        if isinstance(candidate, str) and candidate.strip():
            p.markdown = candidate.strip()
            break
    p.title, fallback, p.links = html_to_md(p.html, p.url)
    p.markdown = p.markdown or fallback
    p.text = p.markdown


def fetch_crawl4ai(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
    use_cache: bool = True,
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
        mode = await cache_mode(use_cache and not private)
        from crawl4ai import AsyncWebCrawler, CrawlerRunConfig
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        bcfg = _make_browser_config(proxy=proxy)
        md_gen = DefaultMarkdownGenerator(content_filter=PruningContentFilter())
        rcfg = CrawlerRunConfig(cache_mode=mode, page_timeout=int(timeout * 1000), markdown_generator=md_gen, verbose=False)
        async with AsyncWebCrawler(config=bcfg, base_directory=str(cache_root().parent)) as crawler:
            _attach_ssrf_hook(crawler, private=private)
            return await crawler.arun(url=url, config=rcfg)

    try:
        res = run_async(_run())
        final_url = str(getattr(res, "redirected_url", None) or getattr(res, "url", None) or url)
        validate_public_url(final_url, allow_private=private)
        p.url = final_url
        success = bool(getattr(res, "success", False))
        p.status = _response_status(res)
        if not success:
            p.error = str(getattr(res, "error_message", "crawl4ai failed"))[:240]
        elif not p.status:
            p.error = "transport_error"
        else:
            _extract_page(p, res)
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
    """Firecrawl `/map` equivalent powered by Crawl4AI `AsyncUrlSeeder` (sitemap + Common Crawl + BM25) and optional pure-HTTP `/llms.txt`."""
    src_parts = [s.strip().lower() for s in (source or "sitemap+cc").split("+") if s.strip()]
    want_llms = "llms" in src_parts
    seeder_parts = [s for s in src_parts if s != "llms"]
    seeder_source = "+".join(seeder_parts)
    if seeder_source and not is_module_enabled("browser_crawl4ai"):
        return {"ok": False, "error": "detached: browser_crawl4ai disabled", "urls": []}
    raw = domain_or_url.strip()
    probe_url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
    try:
        clean_url, _ = validate_public_url(probe_url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "urls": []}
    domain = urllib.parse.urlsplit(clean_url).netloc.lower()
    cap = max(1, int(max_urls))

    async def _seed() -> list[dict[str, Any]]:
        cache_root()
        from crawl4ai import AsyncUrlSeeder, SeedingConfig

        cfg = SeedingConfig(
            source=seeder_source,
            pattern=pattern or "*",
            extract_head=bool(extract_head or query.strip()),
            max_urls=max(1, min(cap, 500)),
            hits_per_sec=5,
            query=query.strip() or None,
            scoring_method="bm25",
            filter_nonsense_urls=True,
            verbose=False,
        )
        async with AsyncUrlSeeder() as seeder:
            return list(await seeder.urls(domain, cfg))

    try:
        safe_rows: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        llms_found = False
        if want_llms:
            llms_res = discover_llms_txt(clean_url, max_shards=0, private=private)
            llms_found = bool(llms_res.get("llms_txt_found"))
            q_terms = [t.lower() for t in query.split() if len(t) >= 2]
            pat = (pattern or "*").strip()
            for item in llms_res.get("links") or []:
                u = str(item.get("url") or "")
                title = str(item.get("title") or "")
                if not u or u in seen_urls:
                    continue
                if pat and pat != "*" and not fnmatch.fnmatch(u, pat) and not fnmatch.fnmatch(urllib.parse.urlsplit(u).path, pat):
                    continue
                if q_terms and not any(t in f"{title} {u}".lower() for t in q_terms):
                    continue
                seen_urls.add(u)
                safe_rows.append({"url": u, "title": title, "source": "llms.txt"})

        rows = run_async(_seed()) if seeder_source else []
        for r in rows:
            u = str(r.get("url") or "") if isinstance(r, dict) else str(r)
            try:
                validate_public_url(u, allow_private=private, resolve_dns=False)
            except NetGuardError:
                continue
            if u not in seen_urls:
                seen_urls.add(u)
                safe_rows.append(r if isinstance(r, dict) else {"url": u})
        final_rows = safe_rows[:cap]
        eng_name = "http:llms.txt" if not seeder_source else ("crawl4ai:AsyncUrlSeeder+llms" if want_llms else "crawl4ai:AsyncUrlSeeder")
        return {
            "ok": True,
            "engine": eng_name,
            "domain": domain,
            "source": source,
            "llms_txt_found": llms_found,
            "count": len(final_rows),
            "urls": final_rows,
        }
    except Exception as exc:
        return {"ok": False, "engine": "crawl4ai:AsyncUrlSeeder", "domain": domain, "error": scrub_credentials(str(exc)), "urls": []}


def _result_row(result: Any, *, engine: str, private: bool, batch: Batch | None = None) -> dict[str, Any]:
    p = Page(url="", engine=engine)
    try:
        final = str(getattr(result, "redirected_url", None) or getattr(result, "url", None) or "")
        p.url = batch.check_url(final) if batch else validate_public_url(final, allow_private=private)[0]
        p.status = _response_status(result)
        error = getattr(result, "error_message", None) or getattr(getattr(result, "dispatch_result", None), "error_message", None)
        if getattr(result, "success", None) is not True or error:
            p.error = str(error or "crawl4ai failed")
        else:
            _extract_page(p, result)
            if tables := getattr(result, "tables", None):
                p.meta["tables"] = tables[:10]
            if headers := getattr(result, "response_headers", None):
                p.meta["content_signals"] = parse_content_signals(headers)
    except Exception as exc:
        p.error = f"{type(exc).__name__}: {exc}"
    return page_row(p)


def _format_results(raw_results: list[Any], *, engine: str, private: bool) -> dict[str, Any]:
    """Deep crawls discover URLs dynamically and have no fixed input slots."""
    return summarize(engine, [_result_row(r, engine=engine, private=private) for r in raw_results])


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
    batch = Batch(
        urls, "crawl4ai:arun_many", private=private, proxy=proxy,
        disabled="" if is_module_enabled("browser_crawl4ai") else "detached: browser_crawl4ai disabled",
    )
    if not batch.requests:
        return batch.report()
    # arun_many streams in completion order. Consume each source occurrence once,
    # never matching by redirected_url or borrowing a neighbour's result.
    pending: dict[str, deque[int]] = defaultdict(deque)
    for index, url in batch.requests.items():
        pending[url].append(index)

    async def _accept(result: Any) -> None:
        source = getattr(result, "url", None)
        if not isinstance(source, str) or not pending.get(source):
            batch.unexpected += 1
            return
        index = pending[source].popleft()
        batch.rows[index] = await asyncio.to_thread(_result_row, result, engine=batch.engine, private=private, batch=batch)

    async def _run_many() -> None:
        mode = await cache_mode(use_cache and not private)
        from crawl4ai import AsyncWebCrawler, BM25ContentFilter, CrawlerRunConfig, MemoryAdaptiveDispatcher
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

        bcfg = _make_browser_config(proxy=proxy)
        cfilter = BM25ContentFilter(user_query=query.strip()) if query.strip() else PruningContentFilter(threshold=0.48)
        rcfg = CrawlerRunConfig(
            markdown_generator=DefaultMarkdownGenerator(content_filter=cfilter),
            cache_mode=mode,
            stream=True,
            verbose=False,
        )
        dispatcher = MemoryAdaptiveDispatcher(
            memory_threshold_percent=float(memory_threshold),
            max_session_permit=max(1, min(int(max_concurrency), 12)),
        )
        async with AsyncWebCrawler(config=bcfg, base_directory=str(cache_root().parent)) as crawler:
            _attach_ssrf_hook(crawler, private=private)
            stream = await crawler.arun_many(urls=list(batch.requests.values()), config=rcfg, dispatcher=dispatcher)
            if hasattr(stream, "__aiter__"):
                async for item in stream:
                    await _accept(item)
            elif isinstance(stream, list):
                for item in stream:
                    await _accept(item)

    try:
        run_async(_run_many())
    except Exception as exc:
        batch.error = f"{type(exc).__name__}: {exc}"

    return batch.report()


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
        cand = fetch_http(llms_url, timeout=6.0, proxy=proxy, private=private, use_cache=use_cache and not private, follow_alt_md=False, probe_rsc=False)
        ctype = str(cand.meta.get("content_type") or "").lower()
        if cand.ok() and not cand.html and "html" not in ctype and "#" in cand.markdown and len(cand.markdown) >= 40:
            llms_txt = cand.markdown[:12000]

    async def _run() -> list[Any]:
        mode = await cache_mode(use_cache and not private)
        from crawl4ai import AsyncWebCrawler, BM25ContentFilter, CrawlerRunConfig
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
            cache_mode=mode,
            verbose=False,
        )
        async with AsyncWebCrawler(config=bcfg, base_directory=str(cache_root().parent)) as crawler:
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
