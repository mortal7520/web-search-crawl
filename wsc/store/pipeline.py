"""L4a crawl-to-memory pipeline bridging pure L2 `wsc.fetch.browsers_crawl` with L4a `MemoryStore` (zero upward L2->L4 edges)."""

from __future__ import annotations

from typing import Any

from wsc.fetch.browsers_crawl import crawl_batch_pages, crawl_site_pages, map_site
from wsc.store.memory import MemoryStore


def _ingest_pages(pages: list[dict[str, Any]]) -> int:
    mem = MemoryStore()
    count = 0
    for pg in pages:
        if not pg.get("error") and 200 <= int(pg.get("status") or 0) < 400 and (pg.get("markdown") or "").strip():
            mem.ingest(url=str(pg["url"]), title=str(pg.get("title") or ""), markdown=str(pg["markdown"]), build_fts=False)
            count += 1
    if count > 0:
        mem.rebuild_indexes()
    return count


def crawl_batch(
    urls: list[str],
    *,
    query: str = "",
    max_concurrency: int = 6,
    memory_threshold: float = 75.0,
    use_cache: bool = True,
    ingest_memory: bool = False,
    proxy: str | None = None,
    private: bool = False,
) -> dict[str, Any]:
    res = crawl_batch_pages(
        urls,
        query=query,
        max_concurrency=max_concurrency,
        memory_threshold=memory_threshold,
        use_cache=use_cache,
        proxy=proxy,
        private=private,
    )
    if ingest_memory and res.get("ok") and res.get("pages"):
        res["ingested_pages"] = _ingest_pages(res["pages"])
    return res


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
    proxy: str | None = None,
    private: bool = False,
) -> dict[str, Any]:
    res = crawl_site_pages(
        start_url,
        max_depth=max_depth,
        max_pages=max_pages,
        query=query,
        url_patterns=url_patterns,
        include_external=include_external,
        check_llms_txt=check_llms_txt,
        use_cache=use_cache,
        proxy=proxy,
        private=private,
    )
    if ingest_memory and res.get("ok") and res.get("pages"):
        res["ingested_pages"] = _ingest_pages(res["pages"])
    return res


__all__ = ["crawl_batch", "crawl_site", "map_site"]
