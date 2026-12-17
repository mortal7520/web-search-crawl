"""L5 Official `mcp` v2 `MCPServer` for `agent-reach` (full 59-platform catalog, `.env` Tier-0 APIs, BanditRouter, multi-round `deep_research` v2, and process-level `fd=1` stdio isolation)."""

from __future__ import annotations

import json
import os
from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("agent-reach")


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


@mcp.tool()
def search(query: str, platform: str = "web", limit: int = 10, cache_ttl: int = 120) -> str:
    """Search public web or any of 59 declarative platforms via Tier-0 APIs + OSS CLIs + true Per-Source RRF + Rust rensa + RTX Qwen3 rerank."""
    from wsc.search.deep_research import federated_search as _fed

    return _j(_fed(query, platform=platform, limit=limit, cache_ttl=float(cache_ttl)))


@mcp.tool()
def federated_search(query: str, limit: int = 10, cache_ttl: int = 120) -> str:
    """Federated multi-engine search across Tier-0 APIs, ddgs, mcporter (Exa + open-websearch), openserp, and Tailnet SearXNG."""
    from wsc.search.deep_research import federated_search as _fed

    return _j(_fed(query, platform="web", limit=limit, cache_ttl=float(cache_ttl)))


@mcp.tool()
def read_url(url: str, engine: str = "auto", use_cache: bool = True) -> str:
    """Read a public URL to clean Markdown via curl_cffi/wreq -> Obscura Rust -> Cloudflare -> Scrapling/Crawl4AI/CloakBrowser."""
    from wsc.fetch.router import fetch

    return _j(fetch(url, engine=engine, use_cache=use_cache).to_dict())


@mcp.tool()
def research(query: str, limit: int = 6, rounds: int = 2, schema_version: int = 2,
             target: str = "", platform: str = "web", brief: bool = False, sources: list[str] | None = None,
             track: str | None = None, recall: str | None = None,
             find: str | None = None, column: str = "full", max_fetch: int | None = None) -> str:
    """Research a question. max_fetch limits first-round source reads, including paper lookups. Later rounds have separate allowances. Zero disables source reads. Set brief=true in v2 for readable excerpts and sources. Optional target title or repository and platform web or github. For comparison pass sources (1–8 public URLs, subject to limit) instead of target. Web v2 only, no redirects or search. Opt in with track='new' or a prior tracking.ref. Use recall=ref with the same query and scope for offline history. For a pinned arXiv ID use find to locate a literal PDF phrase and column full, left or right (web v2, limit >=2, no tracking or sources)."""
    from wsc.search.brief import render_brief
    from wsc.surfaces.research import research_result

    if brief and schema_version <= 1:
        return _j({"ok": False, "error": "brief_requires_v2"})
    result = research_result(query, find=find, column=column, limit=limit, max_fetch=max_fetch, rounds=rounds, schema_version=schema_version,
                           target=target, platform=platform, sources=sources, track=track, recall=recall)
    return render_brief(result) if brief else _j(result)


@mcp.tool()
def list_platforms() -> str:
    """List all 59 supported platforms, aliases, and categories."""
    from wsc.search.catalog import list_all_platforms

    return _j(list_all_platforms())


@mcp.tool()
def route_url(url: str) -> str:
    """Recommend exact platform, transport, and fallback engine chain for a URL."""
    from wsc.search.catalog import route_url as _route

    return _j(_route(url))


@mcp.tool()
def get_status() -> str:
    """Inspect active OSS modules, UsedBy contracts, Tier-0 API readiness, and RTX 5070 Ti Vulkan GPU."""
    from wsc.governance.audit import load_or_run_audit
    from wsc.gpu import probe_vulkan
    from wsc.search.catalog import PLATFORM_CATALOG
    from wsc.search.providers import available_tier0_providers

    return _j({
        "schema_version": "4.2",
        "platforms_count": len(PLATFORM_CATALOG),
        "tier0_active": [name for name, _ in available_tier0_providers()],
        "audit": load_or_run_audit(),
        "gpu": probe_vulkan(),
    })


def main() -> None:
    transport = os.environ.get("WSC_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "streamable-http":
        mcp.run(transport="streamable-http")
    else:
        from wsc.surfaces.mcp_crawl import run_stdio_isolated

        run_stdio_isolated(mcp)


if __name__ == "__main__":
    main()
