"""Backward-compatible MCP server shim (`wsc.surfaces.mcp_crawl`)."""

from wsc.surfaces.mcp_crawl import main, mcp

__all__ = ["main", "mcp"]

if __name__ == "__main__":
    main()
