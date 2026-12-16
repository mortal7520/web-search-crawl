"""L4a crawl-to-memory pipeline bridging pure L2 `wsc.fetch` with L4a `MemoryStore` (zero upward L2->L4 edges)."""

from __future__ import annotations

from typing import Any

from wsc.fetch.browsers_crawl import crawl_batch_pages, crawl_site_pages, map_site
from wsc.store.memory import MemoryStore


def ingest_pages(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Ingest successful pages into `MemoryStore`, checking per-page outcomes and only rebuilding indexes on real writes."""
    mem = None
    count = 0
    errors: list[dict[str, str]] = []
    for pg in pages:
        meta = pg.get("meta") or {}
        if pg.get("ok") is False or meta.get("text_quality") in {"low", "incomplete"}:
            continue
        if (meta.get("content_signals") or {}).get("allow_cache") is False:
            continue
        if not pg.get("error") and 200 <= int(pg.get("status") or 0) < 400 and (pg.get("markdown") or "").strip():
            if mem is None:
                mem = MemoryStore()
            url = str(pg["url"])
            res = mem.ingest(url=url, title=str(pg.get("title") or ""), markdown=str(pg["markdown"]), build_fts=False)
            if res.get("ok") and int(res.get("chunks") or 0) > 0:
                count += 1
            elif not res.get("ok"):
                errors.append({"url": url, "error": str(res.get("error") or "ingest_failed")})
    index_res: dict[str, Any] = {"ok": True, "errors": []}
    if count > 0 and mem is not None:
        index_res = mem.rebuild_indexes()
    return {
        "ingested_pages": count,
        "ingest_errors": errors,
        "index_ok": bool(index_res.get("ok", True)),
        "index_errors": list(index_res.get("errors") or []),
    }


def attach_ingestion(res: dict[str, Any]) -> dict[str, Any]:
    """Attach verified ingestion counts & errors to any batch/site crawl result dict."""
    if res.get("pages"):
        info = ingest_pages(res["pages"])
        res["ingested_pages"] = info["ingested_pages"]
        if info["ingest_errors"]:
            res["ingest_errors"] = info["ingest_errors"]
        if not info["index_ok"]:
            res["index_errors"] = info["index_errors"]
    else:
        res["ingested_pages"] = 0
    return res


def crawl_batch(
    urls: list[str],
    *,
    engine: str = "crawl4ai",
    query: str = "",
    max_concurrency: int = 6,
    memory_threshold: float = 75.0,
    use_cache: bool = True,
    ingest_memory: bool = False,
    proxy: str | None = None,
    private: bool = False,
) -> dict[str, Any]:
    if engine.strip().lower() == "scrapling":
        from wsc.fetch.browsers_stealth import fetch_batch_stealth

        res = fetch_batch_stealth(urls, max_pages=max_concurrency, proxies=[proxy] if proxy else None, private=private)
    else:
        res = crawl_batch_pages(
            urls,
            query=query,
            max_concurrency=max_concurrency,
            memory_threshold=memory_threshold,
            use_cache=use_cache,
            proxy=proxy,
            private=private,
        )
    if ingest_memory and res.get("pages"):
        try:
            attach_ingestion(res)
        except Exception as exc:
            res.update(ok=False, error=f"ingestion_failed: {type(exc).__name__}")
        if res.get("ingest_errors") or "index_errors" in res:
            res["ok"] = False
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
    if ingest_memory and res.get("pages"):
        attach_ingestion(res)
    return res


__all__ = ["attach_ingestion", "crawl_batch", "crawl_site", "ingest_pages", "map_site"]
