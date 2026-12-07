"""Thin `agent-reach` MCP shim delegating directly to L5 `wsc.surfaces.mcp_search` (59 platforms, Tier-0 APIs, deep_loop v2, fd=1 isolated)."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[4])
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from wsc.surfaces.mcp_search import (  # noqa: E402
    federated_search,
    get_status,
    list_platforms,
    main,
    mcp,
    read_url,
    research,
    route_url,
    search,
)

__all__ = [
    "federated_search",
    "get_status",
    "list_platforms",
    "main",
    "mcp",
    "read_url",
    "research",
    "route_url",
    "search",
]

if __name__ == "__main__":
    main()
