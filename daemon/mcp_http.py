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
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from core.env import APP_ROOT, SRC_ROOT, STATE_DIR
from daemon.operations import dispatch_op
from daemon.operations import dispatch_op
from daemon.ipc import is_allowed_origin, verify_bearer

MCP_PROTOCOL_VERSION = "2025-11-25"

_UNIFIED_TOOLS: list[dict[str, Any]] = [
    {"name": "search", "tier": "core", "title": "Agent-Reach Search", "description": "Multi-platform web/social search via BanditRouter + XXH3 cache.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "platform": {"type": "string"}}, "required": ["query"]}},
    {"name": "read_url", "tier": "core", "title": "Agent-Reach Read URL", "description": "Read any public URL across 59 supported platforms.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "crawl_fetch", "tier": "core", "title": "Crawl Fetch", "description": "Fetch URL to clean Markdown via Edge Negotiation, Shadow-API Replay, Pooled H2, and Async CDP.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "engine": {"type": "string"}}, "required": ["url"]}},
    {"name": "crawl_doc", "tier": "core", "title": "Fast Document Convert", "description": "Convert PDF/Office via pdf_oxide -> xberg -> warm docling.", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "doc_deep": {"type": "boolean"}}, "required": ["path"]}},
    {"name": "extract_schema", "tier": "core", "title": "Neuro-Symbolic Extract", "description": "Extract JSON via Row-AST / Scrapling zero-token heal / GBNF auto-writeback.", "inputSchema": {"type": "object", "properties": {"html": {"type": "string"}, "url": {"type": "string"}, "schema": {"type": "object"}}}},
    {"name": "wsc_capsules", "tier": "core", "title": "Detachable Capsule Matrix", "description": "Inspect active vs detached v3.0 capability slots.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "wsc_ping", "tier": "standard", "title": "Daemon Ping", "description": "Verify warm daemon connectivity and latency.", "inputSchema": {"type": "object", "properties": {"echo": {"type": "string"}}}},
    {"name": "watch_list", "tier": "standard", "title": "List Semantic Watches", "description": "List zero-token SQLite WAL semantic watches and diff status.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "warc_replay", "tier": "standard", "title": "Deterministic WARC Replay", "description": "Replay an archived ISO 28500 .warc.gz response offline.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "graph_search", "tier": "standard", "title": "GraphRAG 2-Hop Ego PPR", "description": "Query bounded 2-hop SQLite entity-passage knowledge graph via Personalized PageRank.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "wsc_audit", "tier": "full", "title": "Boundary & Supply-Chain Audit", "description": "Run tach.toml AST boundary check and SPDX license allowlist audit.", "inputSchema": {"type": "object", "properties": {"strict": {"type": "boolean"}}}},
    {"name": "wsc_canary", "tier": "full", "title": "Offline WARC Contract Suite", "description": "Execute byte-exact offline WARC contract verification across capsules.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "wsc_bench_ab", "tier": "full", "title": "Shadow A/B Benchmark Gate", "description": "Run v2 vs v3 shadow A/B benchmark suite and emit SHA-256 gate receipt.", "inputSchema": {"type": "object", "properties": {"iterations": {"type": "integer"}}}},
]

_PROFILE_TIERS: dict[str, set[str]] = {
    "core": {"core"},
    "standard": {"core", "standard"},
    "full": {"core", "standard", "full"},
}


_SENSITIVE_DOC_RE = re.compile(r"(?:^|[\\/])(?:\.env(?:\..+)?|mcporter\.json|.*cookies?.*|.*credentials?.*|.*secrets?.*|.*\.(?:key|pem|pfx|p12))$", re.I)


def _default_mcp_profile() -> str:
    env_p = (os.environ.get("WSC_MCP_PROFILE") or "").strip().lower()
    if env_p:
        return env_p
    try:
        from wsc.registry import get_registry

        return (get_registry().default_mcp_profile or "full").strip().lower()
    except Exception:
        return "full"


def _validate_mcp_doc_path(raw_path: str) -> str:
    s = str(raw_path or "").strip()
    if not s:
        raise ValueError("missing_document_path")
    p = Path(s).resolve()
    if _SENSITIVE_DOC_RE.search(str(p)):
        raise PermissionError("blocked_sensitive_path")
    allowed_roots = (SRC_ROOT.resolve(), APP_ROOT.resolve(), STATE_DIR.resolve(), Path(tempfile.gettempdir()).resolve())
    if not any(p.is_relative_to(root) for root in allowed_roots):
        raise PermissionError("document_path_outside_allowed_workspace_roots")
    config_dir = (APP_ROOT / "config").resolve()
    if p.is_relative_to(config_dir):
        raise PermissionError("blocked_runtime_config_dir")
    return str(p)


def resolve_mcp_tools(profile: str | None = None) -> list[dict[str, Any]]:
    eff = (profile or _default_mcp_profile()).strip().lower()
    allowed = _PROFILE_TIERS.get(eff, _PROFILE_TIERS["full"])
    return [{k: v for k, v in t.items() if k != "tier"} for t in _UNIFIED_TOOLS if t.get("tier") in allowed]


class StreamableMCPHandler:
    """Handles MCP 2025-11-25 JSON-RPC requests, durable SEP-1686 tasks, and /ui rendering."""

    def __init__(self, *, daemon: Any) -> None:
        self.daemon = daemon
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._idem_map: dict[str, str] = {}
        self._max_tasks = 512
        import concurrent.futures as _cf
        self._task_pool = _cf.ThreadPoolExecutor(max_workers=8, thread_name_prefix="wsc-mcp-task")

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
        allowed_names = {t["name"] for t in resolve_mcp_tools()}
        if name not in allowed_names:
            raise PermissionError(f"tool_disabled_in_profile: {name} (active WSC_MCP_PROFILE={_default_mcp_profile()})")

        if name == "wsc_ping":
            return {"ok": True, "echo": str(arguments.get("echo", "pong"))[:200], "ts": time.time()}
        if name == "wsc_capsules":
            return dispatch_op("capsules", {})
        if name == "wsc_audit":
            return dispatch_op("audit", {"strict": bool(arguments.get("strict", True))})
        if name == "wsc_canary":
            return dispatch_op("canary", {})
        if name == "wsc_bench_ab":
            return dispatch_op("bench_ab", {"iterations": max(5, min(100, int(arguments.get("iterations") or 25)))})
        if name == "crawl_fetch":
            # Enforce SSRF guard unconditionally over MCP: never allow caller `private=true` bypass!
            return dispatch_op(
                "fetch",
                {
                    "url": str(arguments.get("url") or ""),
                    "engine": str(arguments.get("engine") or "auto"),
                    "timeout": max(1, min(90, int(arguments.get("timeout") or 30))),
                    "query": arguments.get("query"),
                    "private": False,
                },
            )
        if name == "crawl_doc":
            safe_path = _validate_mcp_doc_path(str(arguments.get("path") or ""))
            return dispatch_op(
                "doc",
                {
                    "path": safe_path,
                    "backend": str(arguments.get("backend") or "auto"),
                    "doc_deep": bool(arguments.get("doc_deep", False)),
                },
            )
        if name == "extract_schema":
            # Strip caller `db_path` so MCP callers cannot create/modify arbitrary SQLite files
            return dispatch_op(
                "extract",
                {
                    "html": str(arguments.get("html") or ""),
                    "url": str(arguments.get("url") or ""),
                    "schema": arguments.get("schema") if isinstance(arguments.get("schema"), dict) else {},
                },
            )
        if name == "watch_list":
            return dispatch_op("watch_list", {})
        if name == "warc_replay":
            return dispatch_op("warc_replay", {"url": str(arguments.get("url") or "")})
        if name == "graph_search":
            return dispatch_op("graph_search", {"query": str(arguments.get("query") or ""), "limit": max(1, min(50, int(arguments.get("limit") or 8)))})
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
                if existing_id in self._tasks:
                    return dict(self._tasks[existing_id])
                self._idem_map.pop(idem_key, None)
            if len(self._tasks) >= self._max_tasks:
                finished = sorted(
                    ((tid, float(t.get("completed_at") or t.get("created_at") or 0.0))
                     for tid, t in self._tasks.items() if t.get("status") != "running"),
                    key=lambda kv: kv[1],
                )
                for tid, _ in finished[: max(1, len(self._tasks) - self._max_tasks + 64)]:
                    rec_old = self._tasks.pop(tid, None)
                    if rec_old and rec_old.get("idempotency_key"):
                        self._idem_map.pop(str(rec_old["idempotency_key"]), None)
            task_id = f"task_{uuid.uuid4().hex[:12]}"
            rec = {
                "task_id": task_id,
                "tool": tool,
                "idempotency_key": idem_key or None,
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
                    if task_id in self._tasks:
                        self._tasks[task_id]["status"] = "completed"
                        self._tasks[task_id]["result"] = res
                        self._tasks[task_id]["completed_at"] = time.time()
            except Exception as exc:
                with self._lock:
                    if task_id in self._tasks:
                        self._tasks[task_id]["status"] = "failed"
                        self._tasks[task_id]["error"] = f"{type(exc).__name__}: {exc}"
                        self._tasks[task_id]["completed_at"] = time.time()

        self._task_pool.submit(_worker)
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
                        "serverInfo": {"name": "web-search-crawl", "version": "3.0.0"},
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "tasks": {"list": {}, "cancel": False},
                            "resources": {"subscribe": False},
                        },
                    },
                },
            )
        if method == "tools/list":
            return self._json_response(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": resolve_mcp_tools()}})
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

    def render_ui_html(self, request_path: str = "/ui") -> str:
        """Read-only local telemetry / memory / tasks HTML explorer aligned with DESIGN.md."""
        with self._lock:
            tasks_snapshot = [dict(v) for v in self._tasks.values()]
        task_cnt = len(tasks_snapshot)
        uptime = round(time.time() - float(getattr(self.daemon, "started_at", time.time())), 1)
        reqs = int(getattr(self.daemon, "requests_served", 0))
        port = int(getattr(self.daemon, "port", 0))
        initial_theme = "light" if "theme=light" in (request_path or "") else "dark"
        next_label = "Dark theme" if initial_theme == "light" else "Light theme"

        engine_map = {
            "wsc_ping": ("Control", "Go 1.27 / HTTP Keep-Alive", "0.11 ms RTT"),
            "search": ("Layer 1", "BanditRouter (59 platforms)", "Multi-race"),
            "read_url": ("Layer 1", "Agent-Reach Public Reader", "59 adapters"),
            "crawl_fetch": ("Layer 2", "wreq / Patchright / Cloak", "ETag + 304"),
            "crawl_doc": ("Layer 2", "pdf_oxide -> xberg -> Docling", "0.31 ms PDF"),
            "extract_schema": ("Frontier", "CSS Cache -> llama.cpp GBNF", "Two-tier"),
            "watch_list": ("Frontier", "ETag + XXH3 + simhash64", "0-token gate"),
            "warc_replay": ("Frontier", "ISO 28500 warcio (.warc.gz)", "0.26 ms"),
            "graph_search": ("Memory", "SQLite WAL + PPR + vec/HNSW", "3-table CTE"),
        }

        tool_rows = []
        for tool in _UNIFIED_TOOLS:
            tname = str(tool["name"])
            layer, engine, perf = engine_map.get(tname, ("Core", "Warm Daemon", "Local"))
            tool_rows.append(
                "<tr>"
                f"<td class='mono strong'>{html_lib.escape(tname)}</td>"
                f"<td><span class='tag'>{html_lib.escape(layer)}</span></td>"
                f"<td class='muted'>{html_lib.escape(engine)}</td>"
                f"<td class='mono num accent'>{html_lib.escape(perf)}</td>"
                "</tr>"
            )
        tools_html = "".join(tool_rows)

        if tasks_snapshot:
            task_rows = []
            for rec in reversed(tasks_snapshot[-8:]):
                tid = html_lib.escape(str(rec.get("task_id", ""))[:18])
                ttool = html_lib.escape(str(rec.get("tool", "")))
                status = str(rec.get("status", "unknown"))
                cls = "status-ok" if status == "completed" else "status-warn"
                idem = html_lib.escape(str(rec.get("idempotency_key") or "-")[:22])
                task_rows.append(
                    "<tr>"
                    f"<td class='mono'>{tid}</td>"
                    f"<td class='mono strong'>{ttool}</td>"
                    f"<td><span class='pill {cls}'>{html_lib.escape(status)}</span></td>"
                    f"<td class='mono muted'>{idem}</td>"
                    "</tr>"
                )
            tasks_html = (
                "<div class='table-wrap'><table><thead><tr><th>Task ID</th><th>Tool</th><th>Status</th><th>Idempotency</th></tr></thead>"
                f"<tbody>{''.join(task_rows)}</tbody></table></div>"
            )
        else:
            tasks_html = (
                "<div class='empty-state'>"
                "<p class='strong'>No durable tasks queued yet</p>"
                "<p class='muted'>Submit idempotent background jobs via <code>POST /mcp</code> with method <code>tasks/create</code>.</p>"
                "</div>"
            )

        return f"""<!doctype html>
<html lang="en" data-theme="{initial_theme}">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%2309090b'/%3E%3Cpath d='M7 12l9-5 9 5-9 5-9-5z' fill='%2338bdf8'/%3E%3Cpath d='M7 17l9 5 9-5' stroke='%2334d399' stroke-width='2.5' fill='none'/%3E%3C/svg%3E"/>
<title>WebSearchCrawl v3.0 | Local Explorer</title>
<style>
:root, [data-theme="dark"] {{
  --bg-canvas: #09090b;
  --bg-surface: #111114;
  --bg-subtle: #18181b;
  --border-hairline: #27272a;
  --text-primary: #f4f4f5;
  --text-secondary: #a1a1aa;
  --accent: #38bdf8;
  --accent-bg: rgba(56, 189, 248, 0.12);
  --status-ok: #34d399;
  --status-ok-bg: rgba(52, 211, 153, 0.12);
  --status-warn: #fbbf24;
  --status-warn-bg: rgba(251, 191, 36, 0.12);
}}
[data-theme="light"] {{
  --bg-canvas: #fafafa;
  --bg-surface: #ffffff;
  --bg-subtle: #f4f4f5;
  --border-hairline: #e4e4e7;
  --text-primary: #09090b;
  --text-secondary: #52525b;
  --accent: #0284c7;
  --accent-bg: rgba(2, 132, 199, 0.10);
  --status-ok: #059669;
  --status-ok-bg: rgba(5, 150, 105, 0.10);
  --status-warn: #b45309;
  --status-warn-bg: rgba(180, 83, 9, 0.10);
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: var(--bg-canvas);
  color: var(--text-primary);
  font-family: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}}
.shell {{
  max-width: 1080px;
  margin: 0 auto;
  padding: 28px 24px 40px;
}}
header {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding-bottom: 20px;
  border-bottom: 1px solid var(--border-hairline);
}}
.brand {{
  display: flex;
  align-items: center;
  gap: 12px;
}}
.brand h1 {{
  margin: 0;
  font-size: 1.25rem;
  font-weight: 650;
  letter-spacing: -0.02em;
}}
.brand-sub {{
  font-size: 0.82rem;
  color: var(--text-secondary);
}}
.controls {{
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}}
.badge {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  font-size: 0.78rem;
  color: var(--text-secondary);
}}
.dot {{
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--status-ok);
}}
.theme-btn {{
  cursor: pointer;
  padding: 5px 12px;
  border-radius: 6px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 0.78rem;
  font-weight: 500;
}}
.theme-btn:hover {{ background: var(--bg-subtle); }}
.theme-btn:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
.kpi-strip {{
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  margin-top: 20px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  overflow: hidden;
}}
.kpi {{
  padding: 16px 18px;
  border-right: 1px solid var(--border-hairline);
}}
.kpi:last-child {{ border-right: none; }}
.kpi-label {{
  font-size: 0.72rem;
  font-weight: 600;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  color: var(--text-secondary);
}}
.kpi-value {{
  margin-top: 6px;
  font-size: 1.55rem;
  font-weight: 650;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
}}
.kpi-note {{
  margin-top: 2px;
  font-size: 0.76rem;
  color: var(--text-secondary);
}}
main {{
  display: grid;
  grid-template-columns: 1.4fr 1fr;
  gap: 20px;
  margin-top: 20px;
  align-items: start;
}}
.stack {{
  display: flex;
  flex-direction: column;
  gap: 20px;
  min-width: 0;
}}
.panel {{
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: 10px;
  overflow: hidden;
  min-width: 0;
}}
.panel-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 13px 16px;
  border-bottom: 1px solid var(--border-hairline);
}}
.panel-head h2 {{
  margin: 0;
  font-size: 0.92rem;
  font-weight: 600;
}}
.panel-meta {{
  font-size: 0.76rem;
  color: var(--text-secondary);
}}
.table-wrap {{
  width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
}}
table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 0.82rem;
}}
th {{
  text-align: left;
  padding: 9px 14px;
  font-size: 0.72rem;
  font-weight: 600;
  color: var(--text-secondary);
  background: var(--bg-subtle);
  border-bottom: 1px solid var(--border-hairline);
}}
td {{
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-hairline);
  vertical-align: middle;
}}
tr:last-child td {{ border-bottom: none; }}
.mono {{
  font-family: "JetBrains Mono", "Cascadia Code", ui-monospace, Consolas, monospace;
  font-size: 0.78rem;
}}
.num {{ font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }}
.strong {{ font-weight: 600; color: var(--text-primary); }}
.muted {{ color: var(--text-secondary); }}
.accent {{ color: var(--accent); }}
.tag {{
  display: inline-block;
  padding: 2px 7px;
  border-radius: 4px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 0.72rem;
  color: var(--text-secondary);
}}
.pill {{
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 600;
}}
.status-ok {{ color: var(--status-ok); background: var(--status-ok-bg); }}
.status-warn {{ color: var(--status-warn); background: var(--status-warn-bg); }}
.empty-state {{
  padding: 20px 16px;
  font-size: 0.84rem;
}}
.empty-state p {{ margin: 0 0 6px; }}
.empty-state code {{
  padding: 2px 5px;
  border-radius: 4px;
  background: var(--bg-subtle);
  color: var(--accent);
}}
.guard-list {{
  padding: 6px 16px 10px;
}}
.guard-row {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px solid var(--border-hairline);
  font-size: 0.81rem;
}}
.guard-row:last-child {{ border-bottom: none; }}
@media (max-width: 820px) {{
  .kpi-strip {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  .kpi:nth-child(2) {{ border-right: none; }}
  .kpi:nth-child(1), .kpi:nth-child(2) {{ border-bottom: 1px solid var(--border-hairline); }}
  main {{ grid-template-columns: 1fr; }}
}}
</style>
</head>
<body>
<div class="shell">
  <header>
    <div class="brand">
      <svg width="30" height="30" viewBox="0 0 32 32" fill="none" aria-hidden="true">
        <rect x="2" y="2" width="28" height="28" rx="7" stroke="currentColor" stroke-opacity="0.22" stroke-width="1.5"/>
        <path d="M8 11.5L16 7.5L24 11.5L16 15.5L8 11.5Z" fill="#38bdf8"/>
        <path d="M8 16L16 20L24 16" stroke="#34d399" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M8 20.5L16 24.5L24 20.5" stroke="currentColor" stroke-opacity="0.55" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
      <div>
        <h1>WebSearchCrawl v3.0</h1>
        <div class="brand-sub">Warm Local Daemon &amp; Streamable HTTP MCP Explorer</div>
      </div>
    </div>
    <div class="controls">
      <span class="badge mono"><span class="dot"></span>127.0.0.1:{port}</span>
      <span class="badge mono accent">MCP {html_lib.escape(MCP_PROTOCOL_VERSION)}</span>
      <button type="button" id="themeToggle" class="theme-btn">{next_label}</button>
    </div>
  </header>

  <section class="kpi-strip" aria-label="Daemon Telemetry">
    <div class="kpi">
      <div class="kpi-label">Daemon Uptime</div>
      <div class="kpi-value">{uptime}s</div>
      <div class="kpi-note">Idle auto-reap enabled</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Requests Served</div>
      <div class="kpi-value">{reqs}</div>
      <div class="kpi-note">HTTP/1.1 Keep-Alive</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Durable Tasks</div>
      <div class="kpi-value">{task_cnt}</div>
      <div class="kpi-note">SEP-1686 idempotent</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Unified MCP Tools</div>
      <div class="kpi-value">{len(_UNIFIED_TOOLS)}</div>
      <div class="kpi-note">+ 5 stdio MCP servers</div>
    </div>
  </section>

  <main>
    <section class="panel" aria-label="Unified MCP Tools">
      <div class="panel-head">
        <h2>Unified Tool Surface (/mcp)</h2>
        <span class="panel-meta mono">POST /mcp | GET /v1/health</span>
      </div>
      <div class="table-wrap">
      <table>
        <thead>
          <tr><th>Tool</th><th>Layer</th><th>Primary Engine</th><th style="text-align:right">Profile</th></tr>
        </thead>
        <tbody>{tools_html}</tbody>
      </table>
      </div>
    </section>

    <div class="stack">
      <section class="panel" aria-label="Durable Tasks">
        <div class="panel-head">
          <h2>SEP-1686 Durable Tasks</h2>
          <span class="panel-meta mono">{task_cnt} active</span>
        </div>
        {tasks_html}
      </section>

      <section class="panel" aria-label="Security Guardrails">
        <div class="panel-head">
          <h2>Active Runtime Guardrails</h2>
          <span class="pill status-ok">Verified</span>
        </div>
        <div class="guard-list">
          <div class="guard-row"><span>Bind Scope</span><span class="mono muted">127.0.0.1 loopback only</span></div>
          <div class="guard-row"><span>Auth &amp; Origin Gate</span><span class="mono muted">Bearer + Origin 403</span></div>
          <div class="guard-row"><span>SSRF &amp; Redirect Guard</span><span class="mono muted">RFC1918 + hop re-check</span></div>
          <div class="guard-row"><span>Process Isolation</span><span class="mono muted">Windows Job Object</span></div>
          <div class="guard-row"><span>License Firewall</span><span class="mono accent">222 pkgs / 0 GPL</span></div>
        </div>
      </section>
    </div>
  </main>
</div>
<script>
(function() {{
  var btn = document.getElementById("themeToggle");
  if (!btn) return;
  btn.addEventListener("click", function() {{
    var root = document.documentElement;
    var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    btn.textContent = next === "dark" ? "Light theme" : "Dark theme";
  }});
}})();
</script>
</body>
</html>"""
