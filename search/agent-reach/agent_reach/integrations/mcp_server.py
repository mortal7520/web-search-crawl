"""Thin official `MCPServer` keeping `agent-reach` MCP tools powered by `wsc` OSS engines."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_SRC = str(Path(__file__).resolve().parents[4])
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("agent-reach")


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


@mcp.tool()
def search(query: str, platform: str = "web", limit: int = 10) -> str:
    """Search public web or platform via ddgs/openserp/mcporter/opencli/gh + Rust rensa dedup + RTX Qwen3 rerank."""
    from wsc.search import federated_search

    return _j(federated_search(query, platform=platform, limit=limit))


@mcp.tool()
def federated_search(query: str, limit: int = 10) -> str:
    """Federated multi-engine search across ddgs, mcporter, openserp, and Tailnet SearXNG."""
    from wsc.search import federated_search as _fed

    return _j(_fed(query, platform="web", limit=limit))


@mcp.tool()
def read_url(url: str, engine: str = "auto") -> str:
    """Read a public URL to Markdown via wreq/curl_cffi -> Obscura Rust -> Cloudflare Edge -> Scrapling/Crawl4AI."""
    from wsc.fetch import fetch

    return _j(fetch(url, engine=engine).to_dict())


@mcp.tool()
def research(query: str, limit: int = 6) -> str:
    """Search and concurrently fetch top results into concise Markdown evidence."""
    import concurrent.futures
    from wsc.fetch import fetch
    from wsc.search import federated_search as _fed

    res = _fed(query, platform="web", limit=limit)
    urls = [r["url"] for r in (res.get("results") or [])[: min(3, limit)]]
    pages = []
    if urls:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as ex:
            pages = [p.to_dict() for p in ex.map(lambda u: fetch(u, timeout=20.0), urls)]
    return _j({"query": query, "search": res, "fetched": pages})


@mcp.tool()
def list_platforms() -> str:
    """List supported OSS search & platform adapters."""
    return _j({"platforms": ["web", "github", "twitter", "xhs", "bilibili", "zhihu", "weibo", "douyin", "tiktok", "reddit", "hackernews"]})


@mcp.tool()
def route_url(url: str) -> str:
    """Recommend best OSS engine for a URL."""
    from wsc.net_guard import NetGuardError, validate_public_url

    try:
        clean, _ = validate_public_url(url, resolve_dns=False)
    except NetGuardError as exc:
        return _j({"ok": False, "error": exc.reason})
    return _j({"ok": True, "url": clean, "recommended_engine": "auto", "chain": ["http", "obscura", "cf", "scrapling", "crawl4ai", "ego"]})


@mcp.tool()
def get_status() -> str:
    """Inspect active OSS modules, GPU, and binaries."""
    from wsc.audit import run_full_audit
    from wsc.gpu import probe_vulkan

    return _j({"audit": run_full_audit(write_receipt=False), "gpu": probe_vulkan()})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
