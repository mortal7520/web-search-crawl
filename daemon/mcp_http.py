"""Unified Streamable HTTP MCP 2025-11-25 router + SEP-1686 durable tasks + read-only /ui explorer.

Implements:
  - Single /mcp endpoint (POST JSON-RPC + GET SSE/info)
  - Strict Origin validation -> HTTP 403 Forbidden (handled upstream in WarmDaemon too)
  - MCP-Protocol-Version: 2025-11-25 header
  - structuredContent + resource_link tool results
  - SEP-1686 experimental durable `tasks` (tasks/create, tasks/get, tasks/list) with idempotency_key dedup (#3394)
  - Lightweight read-only /ui telemetry/memory/watch/WARC HTML explorer (SEP-1865 fallback safe)
"""

from __future__ import annotations

import html as html_lib
import json
import threading
import time
import uuid
from typing import Any

from daemon.ipc import is_allowed_origin, verify_bearer

MCP_PROTOCOL_VERSION = "2025-11-25"

_UNIFIED_TOOLS: list[dict[str, Any]] = [
    {"name": "wsc_ping", "title": "Daemon Ping", "description": "Verify warm daemon connectivity and latency.", "inputSchema": {"type": "object", "properties": {"echo": {"type": "string"}}}},
    {"name": "search", "title": "Agent-Reach Search", "description": "Multi-platform web/social search via BanditRouter.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "platform": {"type": "string"}}, "required": ["query"]}},
    {"name": "read_url", "title": "Agent-Reach Read URL", "description": "Read any public URL across 59 supported platforms.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "crawl_fetch", "title": "Crawl Fetch", "description": "Fetch URL to clean Markdown with Domain Affinity and ETag/304 cache.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "engine": {"type": "string"}}, "required": ["url"]}},
    {"name": "crawl_doc", "title": "Fast Document Convert", "description": "Convert PDF/Office via pdf_oxide -> xberg -> warm docling.", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "doc_deep": {"type": "boolean"}}, "required": ["path"]}},
    {"name": "extract_schema", "title": "Two-Tier Structured Extract", "description": "Extract JSON conforming to schema via cached CSS/RSC or llama.cpp GBNF.", "inputSchema": {"type": "object", "properties": {"html": {"type": "string"}, "url": {"type": "string"}, "schema": {"type": "object"}}}},
    {"name": "watch_list", "title": "List Semantic Watches", "description": "List zero-token SQLite WAL semantic watches and diff status.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "warc_replay", "title": "Deterministic WARC Replay", "description": "Replay an archived ISO 28500 .warc.gz response offline.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "graph_search", "title": "GraphRAG PPR Search", "description": "Query 3-table SQLite WAL entity-passage knowledge graph via Personalized PageRank.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}},
]


class StreamableMCPHandler:
    """Handles MCP 2025-11-25 JSON-RPC requests, durable SEP-1686 tasks, and /ui rendering."""

    def __init__(self, *, daemon: Any) -> None:
        self.daemon = daemon
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._idem_map: dict[str, str] = {}

    def _base_headers(self) -> dict[str, str]:
        return {"MCP-Protocol-Version": MCP_PROTOCOL_VERSION}

    def _json_response(self, status: int, obj: Any) -> tuple[int, bytes, str, dict[str, str]]:
        return (
            status,
            json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            self._base_headers(),
        )

    def _execute_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from daemon.server import _dispatch_op

        if name == "wsc_ping":
            return {"ok": True, "echo": arguments.get("echo", "pong"), "ts": time.time()}
        if name == "crawl_fetch":
            return _dispatch_op("fetch", arguments)
        if name == "crawl_doc":
            return _dispatch_op("doc", arguments)
        if name == "extract_schema":
            return _dispatch_op("extract", arguments)
        if name == "watch_list":
            return _dispatch_op("watch_list", arguments)
        if name == "warc_replay":
            return _dispatch_op("warc_replay", arguments)
        if name == "graph_search":
            return _dispatch_op("graph_search", arguments)
        if name in ("search", "read_url"):
            import sys
            from pathlib import Path

            ar_root = str(Path(__file__).resolve().parents[1] / "search" / "agent-reach")
            if ar_root not in sys.path:
                sys.path.insert(0, ar_root)
            from agent_reach.reading import platforms as ar_platforms

            if name == "search":
                return ar_platforms.search(
                    str(arguments.get("query") or ""),
                    platform=str(arguments.get("platform") or "web"),
                )
            return ar_platforms.read(str(arguments.get("url") or ""))
        raise KeyError(f"unknown_tool: {name}")

    def _create_durable_task(self, params: dict[str, Any]) -> dict[str, Any]:
        tool = str(params.get("tool") or params.get("name") or "")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        idem_key = str(params.get("idempotency_key") or "").strip()

        with self._lock:
            if idem_key and idem_key in self._idem_map:
                existing_id = self._idem_map[idem_key]
                return dict(self._tasks[existing_id])
            task_id = f"task_{uuid.uuid4().hex[:12]}"
            rec = {
                "task_id": task_id,
                "tool": tool,
                "status": "running",
                "created_at": time.time(),
                "completed_at": None,
                "result": None,
                "error": None,
            }
            self._tasks[task_id] = rec
            if idem_key:
                self._idem_map[idem_key] = task_id

        def _worker() -> None:
            try:
                res = self._execute_tool(tool, arguments)
                with self._lock:
                    self._tasks[task_id]["status"] = "completed"
                    self._tasks[task_id]["result"] = res
                    self._tasks[task_id]["completed_at"] = time.time()
            except Exception as exc:
                with self._lock:
                    self._tasks[task_id]["status"] = "failed"
                    self._tasks[task_id]["error"] = f"{type(exc).__name__}: {exc}"
                    self._tasks[task_id]["completed_at"] = time.time()

        threading.Thread(target=_worker, daemon=True).start()
        with self._lock:
            return dict(self._tasks[task_id])

    def handle_get(self, headers: Any, path: str) -> tuple[int, bytes, str, dict[str, str]]:
        if not is_allowed_origin(headers.get("Origin")):
            return self._json_response(403, {"error": "forbidden_origin"})
        if not verify_bearer(headers.get("Authorization"), self.daemon.token):
            return self._json_response(401, {"error": "unauthorized"})
        # Single-shot SSE keepalive / server metadata frame
        sse = f"event: endpoint\ndata: {json.dumps({'protocolVersion': MCP_PROTOCOL_VERSION, 'ui': '/ui'})}\n\n"
        return 200, sse.encode("utf-8"), "text/event-stream; charset=utf-8", self._base_headers()

    def handle_post(self, headers: Any, raw_body: bytes) -> tuple[int, bytes, str, dict[str, str]]:
        if not is_allowed_origin(headers.get("Origin")):
            return self._json_response(403, {"error": "forbidden_origin"})
        if not verify_bearer(headers.get("Authorization"), self.daemon.token):
            return self._json_response(401, {"error": "unauthorized"})
        try:
            msg = json.loads(raw_body.decode("utf-8"))
        except ValueError:
            return self._json_response(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})

        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "initialize":
            return self._json_response(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "serverInfo": {"name": "web-search-crawl-v2", "version": "2.0.0"},
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "tasks": {"list": {}, "cancel": False},
                            "resources": {"subscribe": False},
                        },
                    },
                },
            )
        if method == "tools/list":
            return self._json_response(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _UNIFIED_TOOLS}})
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                out = self._execute_tool(name, args)
                return self._json_response(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                            "structuredContent": out,
                            "isError": False,
                        },
                    },
                )
            except Exception as exc:
                return self._json_response(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                            "isError": True,
                        },
                    },
                )
        if method == "tasks/create":
            rec = self._create_durable_task(params)
            return self._json_response(200, {"jsonrpc": "2.0", "id": req_id, "result": rec})
        if method == "tasks/get":
            tid = str(params.get("task_id") or "")
            with self._lock:
                rec = self._tasks.get(tid)
            if not rec:
                return self._json_response(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32004, "message": "task_not_found"}})
            return self._json_response(200, {"jsonrpc": "2.0", "id": req_id, "result": dict(rec)})
        if method == "tasks/list":
            with self._lock:
                rows = [dict(v) for v in self._tasks.values()]
            return self._json_response(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tasks": rows}})

        return self._json_response(
            200,
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
        )

    def render_ui_html(self) -> str:
        """Read-only local telemetry / memory / tasks HTML dashboard (fallback safe vs ext-apps #671)."""
        with self._lock:
            task_cnt = len(self._tasks)
        uptime = round(time.time() - float(getattr(self.daemon, "started_at", time.time())), 1)
        reqs = int(getattr(self.daemon, "requests_served", 0))
        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
            "<title>WebSearchCrawl V2 — Local Explorer</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;background:#0f172a;color:#e2e8f0}"
            ".grid{display:grid;grid-template-columns:repeat(3,1fr);gap:1rem}.card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:1rem}"
            "h1{margin:0 0 .5rem;font-size:1.4rem}small{color:#94a3b8}code{color:#38bdf8}</style></head>"
            "<body><h1>WebSearchCrawl V2 Warm Daemon</h1>"
            f"<p><small>MCP Streamable HTTP <code>{html_lib.escape(MCP_PROTOCOL_VERSION)}</code> | Localhost-Only Read-Only Explorer</small></p>"
            "<div class='grid'>"
            f"<div class='card'><small>Uptime</small><h2>{uptime}s</h2></div>"
            f"<div class='card'><small>Requests Served</small><h2>{reqs}</h2></div>"
            f"<div class='card'><small>Durable Tasks (SEP-1686)</small><h2>{task_cnt}</h2></div>"
            "</div></body></html>"
        )
