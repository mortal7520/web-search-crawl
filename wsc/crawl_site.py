"""Deep site crawling delegating directly to Tier-0 `/llms.txt` discovery and `Crawl4AI` (`BFSDeepCrawlStrategy` / `BestFirstCrawlingStrategy`)."""

from __future__ import annotations

import urllib.parse
from typing import Any

from wsc.config import is_module_enabled
from wsc.fetch import Page, fetch, html_to_md, run_async
from wsc.memory import MemoryStore
from wsc.net_guard import NetGuardError, scrub_credentials, validate_public_url


def crawl_site(
    start_url: str,
    *,
    max_depth: int = 2,
    max_pages: int = 20,
    query: str = "",
    include_external: bool = False,
    ingest_memory: bool = False,
    check_llms_txt: bool = True,
    private: bool = False,
) -> dict[str, Any]:
    """Deep-crawl a site: checks `/llms.txt` fast-path first, then official Crawl4AI deep strategies."""
    if not is_module_enabled("browser_crawl4ai"):
        return {"ok": False, "error": "detached: browser_crawl4ai disabled", "pages": []}
    try:
        clean_url, _ = validate_public_url(start_url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "pages": []}

    llms_txt = ""
    if check_llms_txt:
        sp = urllib.parse.urlsplit(clean_url)
        llms_url = f"{sp.scheme}://{sp.netloc}/llms.txt"
        cand = fetch(llms_url, engine="http", timeout=6.0, private=private)
        if cand.ok() and "#" in cand.markdown and len(cand.markdown) >= 40:
            llms_txt = cand.markdown[:12000]

    async def _run() -> list[Any]:
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig
        from crawl4ai.content_filter_strategy import PruningContentFilter
        from crawl4ai.deep_crawling import BFSDeepCrawlStrategy, BestFirstCrawlingStrategy
        from crawl4ai.deep_crawling.scorers import KeywordRelevanceScorer
        from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator
        from wsc.net_guard import is_safe_subresource_url

        if query.strip():
            scorer = KeywordRelevanceScorer(keywords=[w for w in query.split() if len(w) >= 2], weight=0.7)
            strategy = BestFirstCrawlingStrategy(
                max_depth=max(0, int(max_depth)),
                include_external=bool(include_external),
                max_pages=max(1, min(int(max_pages), 200)),
                url_scorer=scorer,
            )
        else:
            strategy = BFSDeepCrawlStrategy(
                max_depth=max(0, int(max_depth)),
                include_external=bool(include_external),
                max_pages=max(1, min(int(max_pages), 200)),
            )
        bcfg = BrowserConfig(headless=True, chrome_channel="chrome", channel="chrome", memory_saving_mode=True, text_mode=True, verbose=False)
        md_gen = DefaultMarkdownGenerator(content_filter=PruningContentFilter())
        rcfg = CrawlerRunConfig(deep_crawl_strategy=strategy, markdown_generator=md_gen, verbose=False)
        async with AsyncWebCrawler(config=bcfg) as crawler:
            if not private and hasattr(crawler.crawler_strategy, "set_hook"):
                async def _before_goto(page: Any, context: Any, url: str = "", **kw: Any) -> Any:
                    await page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                    return page

                crawler.crawler_strategy.set_hook("before_goto", _before_goto)
            res = await crawler.arun(url=clean_url, config=rcfg)
            return res if isinstance(res, list) else [res]

    raw_results = run_async(_run())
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
            engine="crawl4ai:deep",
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
        mem.rebuild_fts()

    return {
        "ok": True,
        "engine": "crawl4ai:deep",
        "start_url": clean_url,
        "strategy": "best_first" if query.strip() else "bfs",
        "llms_txt_found": bool(llms_txt),
        "llms_txt_preview": llms_txt[:1000] if llms_txt else "",
        "count": len(pages),
        "pages": pages,
    }
