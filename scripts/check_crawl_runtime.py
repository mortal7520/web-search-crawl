"""Read-only MCP behavior probe. No public request, content, credentials or ingestion."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

ENTRY = Path(__file__).resolve().parents[1] / "crawl" / "mcp_server.py"
SHARED = "http://127.0.0.1:5295/crawl-kit/mcp"
DENIED = ["http://127.0.0.1/", "file:///blocked", "http://127.0.0.1/"]


def matches(result: dict) -> bool:
    rows = result.get("pages")
    return (
        result.get("ok") is False and result.get("count") == result.get("failed") == 3
        and result.get("succeeded") == 0 and isinstance(rows, list) and len(rows) == 3
        and all(isinstance(row, dict) and row.get("input_index") == i and row.get("ok") is False
                and row.get("status") == 0 and row.get("url") == row.get("input_url") == ""
                and str(row.get("error", "")).startswith("Blocked URL scheme:" if i == 1 else "Blocked non-public IP address:")
                for i, row in enumerate(rows))
    )


async def probe(shared: bool) -> dict:
    if shared:
        transport = streamable_http_client(SHARED)
    else:
        params = StdioServerParameters(command=sys.executable, args=["-B", str(ENTRY)], env=dict(os.environ))
        transport = stdio_client(params)
    results = {}
    current = False
    async with transport as streams, ClientSession(*streams[:2]) as client:
        await client.initialize()
        for engine in ("crawl4ai", "scrapling"):
            response = await client.call_tool("crawl_batch", {
                "urls": DENIED, "engine": engine, "ingest_memory": False,
            })
            result = json.loads(response.content[0].text) if not response.is_error else {}
            results[engine] = {"rows": len(result.get("pages", [])), "passed": matches(result)}
        params = None
        while True:
            listing = await client.list_tools(params=params)
            doctor = next((t for t in listing.tools if t.name == "crawl_doctor"), None)
            if doctor is not None or not listing.next_cursor:
                break
            params = types.PaginatedRequestParams(cursor=listing.next_cursor)
        # Do not trigger legacy full audit / network probes on an old endpoint.
        if doctor and "runtime_only" in doctor.input_schema.get("properties", {}):
            response = await client.call_tool("crawl_doctor", {"runtime_only": True})
            info = json.loads(response.content[0].text) if not response.is_error else {}
            sys.path.insert(0, str(ENTRY.parents[1]))
            from wsc.surfaces.mcp_crawl import source_id

            current = (info.get("current") is True and info.get("supervised") is True
                       and info.get("source_id") == source_id())
    return {"passed": current and all(r["passed"] for r in results.values()),
            "current_supervised_worker": current, "engines": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared", action="store_true", help="check the existing local 5295 endpoint")
    args = parser.parse_args()
    try:
        report = asyncio.run(asyncio.wait_for(probe(args.shared), 40))
    except Exception as exc:
        report = {"passed": False, "error": type(exc).__name__}
    print(json.dumps({"target": SHARED if args.shared else "stdio", **report}))
    sys.exit(0 if report["passed"] else 1)
