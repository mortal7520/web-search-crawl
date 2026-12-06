"""Official `mcp` v2 `MCPServer` exposing lean, lazy-loaded OSS tools (`crawl-kit` & unified v4 MCP)."""

from __future__ import annotations

import json
import os
from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("web-search-crawl")


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


@mcp.tool()
def crawl_fetch(url: str, engine: str = "auto", timeout: float = 35.0, use_cache: bool = True) -> str:
    """Fetch a public URL to Markdown via auto|http|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox (with SQLite WAL ETag/304 cache)."""
    from wsc.fetch import fetch

    return _j(fetch(url, engine=engine, timeout=timeout, use_cache=use_cache).to_dict())


@mcp.tool()
def crawl_site(url: str, max_depth: int = 2, max_pages: int = 15, query: str = "", ingest_memory: bool = False) -> str:
    """Deep-crawl a site via official Crawl4AI BFS / Best-First strategies (spills large results to disk)."""
    import time
    from wsc.config import OUT_DIR
    from wsc.crawl_site import crawl_site as _crawl_site

    res = _crawl_site(url, max_depth=max_depth, max_pages=max_pages, query=query, ingest_memory=ingest_memory)
    raw = _j(res)
    if len(raw) > 24_000 and res.get("pages"):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out_file = OUT_DIR / f"crawl_site_{int(time.time())}.json"
        out_file.write_text(raw, encoding="utf-8")
        compact = {
            **{k: v for k, v in res.items() if k != "pages"},
            "output_file": str(out_file),
            "pages": [
                {"url": p.get("url"), "status": p.get("status"), "title": p.get("title"), "chars": len(p.get("markdown") or "")}
                for p in res["pages"]
            ],
        }
        return _j(compact)
    return raw


@mcp.tool()
def crawl_doc(target: str, deep: bool = False) -> str:
    """Convert local PDF/Office files via Rust pdf_oxide / optional isolated IBM Docling (deep=True) / markitdown, or extract video metadata via yt-dlp."""
    from wsc.extract import convert_document, fetch_media_meta

    res = fetch_media_meta(target) if target.startswith(("http://", "https://")) else convert_document(target, deep=deep)
    return _j(res)


@mcp.tool()
def crawl_search(query: str, platform: str = "web", limit: int = 10) -> str:
    """Federated search via ddgs + openserp + mcporter + opencli + Rust rensa dedup + RTX Qwen3 rerank."""
    from wsc.search import federated_search

    return _j(federated_search(query, platform=platform, limit=limit))


@mcp.tool()
def crawl_memory_search(query: str, limit: int = 8) -> str:
    """Hybrid semantic + BM25 search over LanceDB powered by local RTX 5070 Ti Qwen3-Embedding & Reranker."""
    from wsc.memory import MemoryStore

    return _j(MemoryStore().search(query, limit=limit))


@mcp.tool()
def crawl_memory_ingest(url: str, markdown: str, title: str = "") -> str:
    """Ingest Markdown content into LanceDB with RTX 5070 Ti Qwen3 embeddings and Tantivy FTS index."""
    from wsc.memory import MemoryStore

    return _j(MemoryStore().ingest(url=url, title=title, markdown=markdown))


@mcp.tool()
def crawl_vision_locate(screenshot_path: str, target_description: str, width: int = 1920, height: int = 1080, app: str = "") -> str:
    """Locate a desktop UI control via live CuaDriver UIA first (0 GPU), else local RTX 5070 Ti Qwen3-VL loopback (never uploads)."""
    from wsc.desktop import resolve_click_target

    return _j(resolve_click_target(uia_match=None, screenshot_path=screenshot_path or None, target_description=target_description, width=width, height=height, app=app))


@mcp.tool()
def crawl_watch(action: str = "list", url: str = "", label: str = "") -> str:
    """Zero-token URL change monitor (`add`|`list`|`check`) backed by SQLite WAL ETag/304 & SHA-256 unified diff."""
    from wsc.cache import watch_add, watch_list, watch_update
    from wsc.fetch import fetch

    act = (action or "list").strip().lower()
    if act == "list":
        return _j({"ok": True, "watches": watch_list()})
    if act == "add":
        return _j(watch_add(url, label=label) if url else {"ok": False, "error": "url required"})
    if act == "check":
        targets = [url] if url else [w["url"] for w in watch_list()]
        out = []
        for u in targets:
            pg = fetch(u, engine="auto", use_cache=False)
            if not pg.ok():
                out.append({"url": u, "ok": False, "error": pg.error})
            else:
                out.append({"ok": True, **watch_update(u, markdown=pg.markdown, etag=str(pg.meta.get("etag") or ""), last_modified=str(pg.meta.get("last_modified") or ""))})
        return _j({"ok": True, "checked": len(out), "results": out})
    return _j({"ok": False, "error": f"unknown action: {act}"})


@mcp.tool()
def crawl_map(domain: str, query: str = "", source: str = "sitemap+cc", max_urls: int = 50) -> str:
    """Firecrawl `/map` equivalent via Crawl4AI AsyncUrlSeeder (sitemap + Common Crawl + BM25 scoring, 0 browser)."""
    from wsc.crawl_site import map_site

    return _j(map_site(domain, source=source, query=query, max_urls=max_urls))


@mcp.tool()
def crawl_batch(urls: list[str], engine: str = "crawl4ai", query: str = "", max_concurrency: int = 4) -> str:
    """RAM-bounded parallel batch crawl via Crawl4AI MemoryAdaptiveDispatcher or Scrapling AsyncStealthySession."""
    if engine.strip().lower() == "scrapling":
        from wsc.fetch import fetch_batch_stealth

        return _j(fetch_batch_stealth(urls, max_pages=max_concurrency))
    from wsc.crawl_site import crawl_batch as _crawl_batch

    return _j(_crawl_batch(urls, query=query, max_concurrency=max_concurrency))


@mcp.tool()
def crawl_discover_apis(url: str) -> str:
    """Discover Shadow XHR/JSON API endpoints using Scrapling 0.5 StealthySession(record_requests=True)."""
    from wsc.fetch import discover_shadow_apis

    return _j(discover_shadow_apis(url))


@mcp.tool()
def crawl_doctor() -> str:
    """Inspect OSS modules, binaries, RTX 5070 Ti Vulkan GPU, models, CuaDriver, and Tailnet peers."""
    from wsc.audit import run_full_audit
    from wsc.desktop import find_cua_driver, probe_tailnet_peers
    from wsc.gpu import probe_vulkan

    return _j({
        "audit": run_full_audit(write_receipt=False),
        "gpu": probe_vulkan(),
        "cua_driver": find_cua_driver(),
        "tailnet_peers": probe_tailnet_peers(),
    })


def main() -> None:
    transport = os.environ.get("WSC_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "streamable-http":
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
