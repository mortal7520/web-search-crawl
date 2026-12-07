"""L5 Official `mcp` v2 `MCPServer` for `crawl-kit` with process-level `fd=1` stdio isolation (prevents third-party library `print()` from ever corrupting JSON-RPC framing)."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("web-search-crawl")


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


@mcp.tool()
def crawl_fetch(url: str, engine: str = "auto", timeout: float = 35.0, use_cache: bool = True) -> str:
    """Fetch a public URL to Markdown via auto|http|wreq|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox."""
    from wsc.fetch.router import fetch

    return _j(fetch(url, engine=engine, timeout=timeout, use_cache=use_cache).to_dict())


@mcp.tool()
def crawl_site(url: str, max_depth: int = 2, max_pages: int = 15, query: str = "", ingest_memory: bool = False) -> str:
    """Deep-crawl a site via official Crawl4AI BFS / Best-First strategies (spills large results with collision-free filename)."""
    from wsc.kernel.config import OUT_DIR
    from wsc.store.pipeline import crawl_site as _crawl_site

    res = _crawl_site(url, max_depth=max_depth, max_pages=max_pages, query=query, ingest_memory=ingest_memory)
    raw = _j(res)
    if len(raw) > 24_000 and res.get("pages"):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out_file = OUT_DIR / f"crawl_site_{int(time.time())}_{secrets.token_hex(4)}.json"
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
def crawl_doc(target: str, deep: bool = False, ocr: bool = False) -> str:
    """Convert PDF/Image/Office via Rust pdf_oxide / RTX GPU OCR / isolated IBM Docling / markitdown, or video metadata via yt-dlp."""
    from wsc.store.docs_media import convert_document, fetch_media_meta

    res = fetch_media_meta(target) if target.startswith(("http://", "https://")) else convert_document(target, deep=deep, ocr=ocr)
    return _j(res)


@mcp.tool()
def crawl_search(query: str, platform: str = "web", limit: int = 10) -> str:
    """Federated 59-platform search via Tier-0 APIs + ddgs + openserp + mcporter + opencli + true Per-Source RRF + Rust rensa + RTX Qwen3 rerank."""
    from wsc.search.deep_research import federated_search

    return _j(federated_search(query, platform=platform, limit=limit))


@mcp.tool()
def crawl_memory_search(query: str, limit: int = 8, url_prefix: str = "") -> str:
    """Hybrid semantic + BM25 search over LanceDB (`passages_v4`) powered by local RTX 5070 Ti Qwen3."""
    from wsc.store.memory import MemoryStore

    return _j(MemoryStore().search(query, limit=limit, url_prefix=url_prefix))


@mcp.tool()
def crawl_memory_ingest(url: str, markdown: str, title: str = "") -> str:
    """Ingest Markdown content into LanceDB (`passages_v4`) with RTX 5070 Ti Qwen3 embeddings and Tantivy CJK FTS index."""
    from wsc.store.memory import MemoryStore

    return _j(MemoryStore().ingest(url=url, title=title, markdown=markdown))


@mcp.tool()
def crawl_vision_locate(screenshot_path: str, target_description: str, width: int = 1920, height: int = 1080, app: str = "") -> str:
    """Locate a desktop UI control via live CuaDriver UIA first (0 GPU, read-only), else local RTX 5070 Ti Qwen3-VL loopback."""
    from wsc.desktop.cua_vision import resolve_click_target

    return _j(resolve_click_target(uia_match=None, screenshot_path=screenshot_path or None, target_description=target_description, width=width, height=height, app=app))


@mcp.tool()
def crawl_watch(action: str = "list", url: str = "", label: str = "") -> str:
    """Zero-token URL change monitor (`add`|`list`|`check`) with real `If-None-Match` 304 and single-truth archive diff."""
    from wsc.kernel.cache import watch_add, watch_list
    from wsc.kernel.net_guard import NetGuardError, validate_public_url
    from wsc.surfaces.cli import _watch_check_one

    act = (action or "list").strip().lower()
    if act == "list":
        return _j({"ok": True, "watches": watch_list()})
    if act == "add":
        if not url:
            return _j({"ok": False, "error": "url required"})
        try:
            clean_u, _ = validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError as exc:
            return _j({"ok": False, "error": exc.reason})
        return _j(watch_add(clean_u, label=label))
    if act == "check":
        targets = [url] if url else [w["url"] for w in watch_list()]
        out = [_watch_check_one(u) for u in targets]
        return _j({"ok": True, "checked": len(out), "results": out})
    return _j({"ok": False, "error": f"unknown action: {act}"})


@mcp.tool()
def crawl_map(domain: str, query: str = "", source: str = "sitemap+cc", max_urls: int = 50) -> str:
    """Firecrawl `/map` equivalent via Crawl4AI AsyncUrlSeeder (sitemap + Common Crawl + BM25 scoring, 0 browser)."""
    from wsc.fetch.browsers_crawl import map_site

    return _j(map_site(domain, source=source, query=query, max_urls=max_urls))


@mcp.tool()
def crawl_batch(urls: list[str], engine: str = "crawl4ai", query: str = "", max_concurrency: int = 4) -> str:
    """RAM-bounded parallel batch crawl via Crawl4AI MemoryAdaptiveDispatcher or Scrapling AsyncStealthySession."""
    if engine.strip().lower() == "scrapling":
        from wsc.fetch.browsers_stealth import fetch_batch_stealth

        return _j(fetch_batch_stealth(urls, max_pages=max_concurrency))
    from wsc.store.pipeline import crawl_batch as _crawl_batch

    return _j(_crawl_batch(urls, query=query, max_concurrency=max_concurrency))


@mcp.tool()
def crawl_discover_apis(url: str, replay: bool = False) -> str:
    """Discover Shadow XHR/JSON APIs via Scrapling `StealthySession(record_requests=True)` or replay cached GET route over pure HTTP."""
    from wsc.fetch.shadow_api import discover_shadow_apis, replay_shadow_api

    return _j(replay_shadow_api(url) if replay else discover_shadow_apis(url))


@mcp.tool()
def crawl_doctor() -> str:
    """Inspect OSS modules, UsedBy contracts, binaries, RTX 5070 Ti Vulkan GPU, models, CuaDriver, and Tailnet peers."""
    from wsc.desktop.cua_vision import find_cua_driver
    from wsc.governance.audit import run_full_audit
    from wsc.gpu import probe_vulkan
    from wsc.kernel.tailnet import probe_tailnet_peers

    return _j({
        "audit": run_full_audit(write_receipt=False),
        "gpu": probe_vulkan(),
        "cua_driver": find_cua_driver(),
        "tailnet_peers": probe_tailnet_peers(),
    })


def run_stdio_isolated(server: MCPServer) -> None:
    """Run MCP stdio transport on a dedicated dup'd `fd=1` stream while redirecting `sys.stdout` to `sys.stderr` so third-party prints never break JSON-RPC."""
    import anyio
    from io import TextIOWrapper
    from mcp.server.stdio import stdio_server

    raw_out_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = TextIOWrapper(os.fdopen(raw_out_fd, "wb", buffering=0), encoding="utf-8", line_buffering=True)
    sys.stdout = sys.stderr

    low = getattr(server, "_lowlevel_server", None) or getattr(server, "_mcp_server")

    async def _serve() -> None:
        async with stdio_server(stdout=anyio.wrap_file(proto_out)) as (read_stream, write_stream):
            await low.run(
                read_stream,
                write_stream,
                low.create_initialization_options(),
            )

    try:
        anyio.run(_serve)
    finally:
        try:
            proto_out.close()
        except Exception:
            pass


def main() -> None:
    transport = os.environ.get("WSC_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "streamable-http":
        mcp.run(transport="streamable-http")
    else:
        run_stdio_isolated(mcp)


if __name__ == "__main__":
    main()
