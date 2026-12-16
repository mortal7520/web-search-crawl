"""Thin MCP shim keeping `crawl-kit` wired to official `mcp` v2 `MCPServer` (`wsc.mcp_server`)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

def main() -> None:
    from wsc.kernel.config import find_node

    # The persistent host starts this file directly, without the optional
    # profile proxy shown in the README. Keep its stdio connection stable.
    managed = os.environ.get("WSC_MCP_SUPERVISED") == "1"
    stdio = os.environ.get("WSC_MCP_TRANSPORT", "stdio").strip().lower() == "stdio"
    if stdio and not managed:
        node = find_node()
        if node:
            proxy = Path(ROOT) / "wsc" / "surfaces" / "mcp_proxy.mjs"
            profile = os.environ.get("WSC_MCP_PROFILE", "full")
            idle = os.environ.get("WSC_MCP_PROXY_IDLE_MS", "120000")
            if not idle.isdecimal() or not 0 < int(idle) <= 2_147_483_647:
                raise SystemExit("Invalid WSC_MCP_PROXY_IDLE_MS")
            command = [str(node), str(proxy), "--profile", profile, "--idle-ms", idle,
                       "--", sys.executable, "-B", str(Path(__file__).resolve())]
            raise SystemExit(subprocess.call(command))
        if os.environ.get("WSC_MCP_PROFILE", "full") != "full":
            raise SystemExit("MCP profile requires Node.js")
        print("No Node.js available. Restart crawl-kit after updates.", file=sys.stderr)

    from wsc.mcp_server import main as serve

    serve()


if __name__ == "__main__":
    main()
