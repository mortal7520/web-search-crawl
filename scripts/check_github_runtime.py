"""Check legacy and current GitHub MCP catalogs without executing any GitHub tools."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

from mcp import Client, ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

SHARED = "http://127.0.0.1:5295/github/mcp"
WRAPPER = Path(__file__).with_name("github_mcp_wrapper.py")


async def catalog(client):
    names = set()
    params = None
    for _ in range(20):
        page = await client.list_tools(params=params)
        for tool in page.tools:
            if tool.name in names:
                raise ValueError("duplicate tool")
            names.add(tool.name)
        if not page.next_cursor:
            return names
        params = types.PaginatedRequestParams(cursor=page.next_cursor)
    raise ValueError("catalog did not terminate")


async def check(target):
    stream = streamable_http_client(target) if isinstance(target, str) else stdio_client(target)
    async with stream as streams, ClientSession(*streams[:2]) as legacy:
        init = await legacy.initialize()
        old = await catalog(legacy)
    async with Client(target) as current:
        new = await catalog(current.session)
        return {"legacy": init.protocol_version, "current": current.protocol_version,
                "tools": len(old), "same_catalog": old == new,
                "passed": old == new and {"get_commit", "list_commits", "get_latest_release"} <= old}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared", action="store_true")
    args = parser.parse_args()
    target = SHARED if args.shared else StdioServerParameters(command=sys.executable, args=["-B", str(WRAPPER)])
    try:
        report = asyncio.run(asyncio.wait_for(check(target), timeout=45))
    except Exception as exc:
        while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        report = {"passed": False, "error": type(exc).__name__}
        if hasattr(exc, "error_count"):
            report["errors"] = exc.error_count()
    print(json.dumps(report))
    sys.exit(0 if report["passed"] else 1)
