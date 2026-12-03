#!/usr/bin/env python3
"""Warm resident local daemon for WebSearchCrawl V2.

Serves:
  - /v1/health          Bearer-protected daemon health & uptime stats
  - /v1/dispatch        Fast JSON op dispatcher (ping, hash, fetch, search, memory, doc, extract, watch, warc)
  - /v1/shutdown        Clean local shutdown
  - /mcp                Unified Streamable HTTP MCP 2025-11-25 endpoint (delegated to daemon.mcp_http when loaded)
  - /ui                 Read-only local telemetry / memory / watch explorer HTML page
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import ensure_utf8_stdio, free_port
from daemon.ipc import (
    DEFAULT_IDLE_SEC,
    daemon_state_path,
    generate_token,
    is_allowed_origin,
    remove_state,
    verify_bearer,
    write_state,
)

MAX_BODY_BYTES = 8 * 1024 * 1024


def _dispatch_op(op: str, args: dict[str, Any]) -> dict[str, Any]:
    op = (op or "").strip().lower()
    if op == "ping":
        return {"ok": True, "result": {"pong": True, **args}}
    if op == "hash":
        from crawl.cond_cache import simhash64

        text = str(args.get("text") or "")
        return {"ok": True, "result": {"simhash64": simhash64(text), "len": len(text)}}
    if op == "memory_stats":
        from memory.store import get_store

        st = get_store(args.get("memory_dir"))
        return {"ok": True, "result": st.stats()}
    if op == "memory_search":
        from memory.store import get_store

        st = get_store(args.get("memory_dir"))
        return {
            "ok": True,
            "result": st.search(
                str(args.get("query") or ""),
                limit=int(args.get("limit") or 8),
                domain=args.get("domain"),
            ),
        }
    if op == "stats":
        from telemetry.ledger import summarize

        hours = float(args.get("hours") or (float(args.get("days") or 7.0) * 24.0))
        return {"ok": True, "result": summarize(window_hours=max(0.1, hours))}
    if op == "fetch":
        from crawl import crawl as C

        page = C.fetch(
            str(args.get("url") or ""),
            engine=str(args.get("engine") or "auto"),
            timeout=int(args.get("timeout") or 30),
            query=args.get("query"),
            private=bool(args.get("private", False)),
        )
        return {
            "ok": bool(page.ok()),
            "result": {
                "url": page.url,
                "engine": page.engine,
                "status": page.status,
                "title": page.title,
                "markdown": page.markdown[: int(args.get("max_chars") or 20000)],
                "elapsed": round(page.elapsed, 4),
                "error": page.error,
                "meta": page.meta,
            },
        }
    if op == "doc":
        from crawl.doc_pipeline import convert_document

        return {
            "ok": True,
            "result": convert_document(
                str(args.get("path") or ""),
                backend=str(args.get("backend") or "auto"),
                doc_deep=bool(args.get("doc_deep", False)),
            ),
        }
    if op == "warc_replay":
        from crawl.warc_store import get_warc_store

        rec = get_warc_store(args.get("warc_dir")).replay(str(args.get("url") or ""))
        return {"ok": rec is not None, "result": rec}
    if op == "extract":
        from extract.engine import extract_structured

        res = extract_structured(
            str(args.get("html") or ""),
            url=str(args.get("url") or ""),
            schema=args.get("schema") or {},
            db_path=args.get("db_path"),
        )
        return {"ok": bool(res.get("ok")), "result": res}
    if op == "watch_list":
        from watch.engine import WatchEngine

        return {"ok": True, "result": WatchEngine(args.get("db_path")).list_watches()}
    if op == "graph_search":
        from memory.graph import LocalKnowledgeGraph

        g = LocalKnowledgeGraph(args.get("db_path"))
        try:
            return {"ok": True, "result": g.query_ppr(str(args.get("query") or ""), top_k=int(args.get("limit") or 8))}
        finally:
            g.close()
    if op == "modular_fetch":
        from wsc.contracts import FetchRequest
        from wsc.pipeline import execute_modular_fetch

        out = execute_modular_fetch(
            FetchRequest(
                url=str(args.get("url") or ""),
                engine=str(args.get("engine") or "auto"),
                timeout=float(args.get("timeout") or 30),
                query=args.get("query"),
                private=bool(args.get("private", False)),
            )
        )
        return {
            "ok": bool(out.ok()),
            "result": {
                "url": out.url,
                "engine": out.engine,
                "status": out.status,
                "title": out.title,
                "markdown": out.markdown[: int(args.get("max_chars") or 20000)],
                "elapsed_ms": out.elapsed_ms,
                "error": out.error,
                "meta": out.meta,
            },
        }
    if op == "capsules":
        from wsc.registry import get_registry

        reg = get_registry()
        return {"ok": True, "result": {"capsules": reg.statuses(), "default_mcp_profile": reg.default_mcp_profile}}
    if op == "audit":
        from wsc.governance.boundary_guard import run_boundary_audit
        from wsc.governance.supply_chain_gate import run_supply_chain_audit

        b_res = run_boundary_audit()
        s_res = run_supply_chain_audit(strict=bool(args.get("strict", True)))
        return {"ok": bool(b_res["ok"] and s_res["ok"]), "result": {"boundary": b_res, "supply_chain": s_res}}
    if op == "canary":
        from wsc.governance.warc_contracts import run_offline_contracts

        c_res = run_offline_contracts()
        return {"ok": bool(c_res["ok"]), "result": c_res}
    if op == "bench_ab":
        from wsc.governance.ab_bench import run_v3_ab_benchmark

        ab_res = run_v3_ab_benchmark(iterations=int(args.get("iterations") or 25))
        return {"ok": bool(ab_res["ok"]), "result": ab_res}
    return {"ok": False, "error": f"unknown_op: {op}"}


class WarmDaemon:
    """Thread-safe localhost HTTP/1.1 Keep-Alive resident daemon with idle auto-reap."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        state_file: str | Path | None = None,
        idle_timeout_sec: float = DEFAULT_IDLE_SEC,
        token: str | None = None,
    ) -> None:
        self.host = host
        self.requested_port = port
        self.state_file = daemon_state_path(state_file)
        self.idle_timeout_sec = max(1.0, float(idle_timeout_sec))
        self.token = token or generate_token()
        self.started_at = time.time()
        self._last_activity = time.monotonic()
        self._stop_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._reaper_thread: threading.Thread | None = None
        self.port: int = 0
        self.requests_served: int = 0
        self._lock = threading.Lock()
        self._mcp_router: Any = None

    def _get_mcp_router(self) -> Any:
        if self._mcp_router is None:
            try:
                from daemon.mcp_http import StreamableMCPHandler

                self._mcp_router = StreamableMCPHandler(daemon=self)
            except Exception:
                self._mcp_router = False
        return self._mcp_router or None

    def touch(self) -> None:
        with self._lock:
            self._last_activity = time.monotonic()
            self.requests_served += 1

    def start(self) -> dict[str, Any]:
        daemon_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                content_type: str = "application/json; charset=utf-8",
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers)

            def _drain_small_body(self) -> None:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if 0 < n <= 65536:
                    with contextlib.suppress(OSError):
                        self.rfile.read(n)
                self.close_connection = True

            def _check_origin(self, *, drain: bool = False) -> bool:
                origin = self.headers.get("Origin")
                if not is_allowed_origin(origin):
                    if drain:
                        self._drain_small_body()
                    else:
                        self.close_connection = True
                    self._send_json(403, {"ok": False, "error": "forbidden_origin"}, {"Connection": "close"})
                    return False
                return True

            def _check_auth(self) -> bool:
                if not verify_bearer(self.headers.get("Authorization"), daemon_ref.token):
                    self.close_connection = True
                    self._send_json(401, {"ok": False, "error": "unauthorized"}, {"Connection": "close"})
                    return False
                return True

            def _read_body(self) -> bytes:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if n <= 0:
                    return b""
                if n > MAX_BODY_BYTES:
                    raise ValueError("payload_too_large")
                return self.rfile.read(n)

            def do_GET(self) -> None:  # noqa: N802
                daemon_ref.touch()
                if not self._check_origin():
                    return
                path = self.path.split("?", 1)[0]
                if path == "/ui":
                    router = daemon_ref._get_mcp_router()
                    if router is not None:
                        html = router.render_ui_html(self.path)
                        self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")
                        return
                    self._send_bytes(
                        200,
                        b"<!doctype html><html><body><h1>WebSearchCrawl Warm Daemon</h1></body></html>",
                        "text/html; charset=utf-8",
                    )
                    return
                if path == "/mcp":
                    router = daemon_ref._get_mcp_router()
                    if router is None:
                        self._send_json(503, {"ok": False, "error": "mcp_router_unavailable"})
                        return
                    status, body, ctype, extra = router.handle_get(self.headers, self.path)
                    self._send_bytes(status, body, ctype, extra)
                    return
                if not self._check_auth():
                    return
                if path == "/v1/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "pid": os.getpid(),
                            "port": daemon_ref.port,
                            "uptime_sec": round(time.time() - daemon_ref.started_at, 3),
                            "requests_served": daemon_ref.requests_served,
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                daemon_ref.touch()
                if not self._check_origin(drain=True):
                    return
                path = self.path.split("?", 1)[0]
                try:
                    raw = self._read_body()
                except ValueError:
                    self.close_connection = True
                    self._send_json(413, {"ok": False, "error": "payload_too_large"}, {"Connection": "close"})
                    return
                if path == "/mcp":
                    router = daemon_ref._get_mcp_router()
                    if router is None:
                        self._send_json(503, {"ok": False, "error": "mcp_router_unavailable"})
                        return
                    status, body, ctype, extra = router.handle_post(self.headers, raw)
                    self._send_bytes(status, body, ctype, extra)
                    return
                if not self._check_auth():
                    return
                if path == "/v1/shutdown":
                    self._send_json(200, {"ok": True, "stopping": True})
                    threading.Thread(target=daemon_ref.stop, daemon=True).start()
                    return
                if path == "/v1/dispatch":
                    try:
                        req = json.loads(raw.decode("utf-8")) if raw else {}
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": "invalid_json"})
                        return
                    op = str(req.get("op") or "")
                    args = req.get("args") if isinstance(req.get("args"), dict) else {}
                    try:
                        res = _dispatch_op(op, args)
                        self._send_json(200, res)
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

        bind_port = self.requested_port or free_port(None, host=self.host)
        self._server = ThreadingHTTPServer((self.host, bind_port), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        info = {
            "host": self.host,
            "port": self.port,
            "pid": os.getpid(),
            "token": self.token,
            "started_at": self.started_at,
            "idle_timeout_sec": self.idle_timeout_sec,
        }
        write_state(info, self.state_file)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._thread.start()

        def _reaper() -> None:
            while not self._stop_event.wait(1.0):
                if time.monotonic() - self._last_activity >= self.idle_timeout_sec:
                    self.stop()
                    return

        self._reaper_thread = threading.Thread(target=_reaper, daemon=True)
        self._reaper_thread.start()
        return info

    def stop(self) -> None:
        self._stop_event.set()
        srv = self._server
        self._server = None
        if srv is not None:
            with contextlib.suppress(OSError, RuntimeError):
                srv.shutdown()
            with contextlib.suppress(OSError, RuntimeError):
                srv.server_close()
        remove_state(self.state_file, expected_pid=os.getpid())

    def wait(self) -> None:
        while not self._stop_event.wait(0.5):
            pass


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="WebSearchCrawl V2 Warm Resident Daemon")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--state-file", default=None)
    ap.add_argument("--idle-sec", type=float, default=DEFAULT_IDLE_SEC)
    args = ap.parse_args(argv)
    d = WarmDaemon(port=args.port, state_file=args.state_file, idle_timeout_sec=args.idle_sec)
    info = d.start()
    print(json.dumps({"ok": True, "port": info["port"], "pid": info["pid"]}), flush=True)
    try:
        d.wait()
    except KeyboardInterrupt:
        d.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
