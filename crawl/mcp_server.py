"""Thin MCP shim keeping `crawl-kit` wired to official `mcp` v2 `MCPServer` (`wsc.mcp_server`)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from wsc.mcp_server import main

if __name__ == "__main__":
    main()
