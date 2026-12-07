"""Zero-dependency SSRF-guarded stdio-to-Streamable-HTTP bridge for remote MCP endpoints."""

from __future__ import annotations

import contextlib
import argparse
import concurrent.futures
import http.client
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wsc.config import ensure_utf8_stdio
from wsc.net_guard import NetGuardError, scrub_credentials, validate_public_url


def validate_remote_mcp_url(url: str, *, resolve_dns: bool = True) -> tuple[str, list[str]]:
    """Enforce HTTPS and public-IP/SSRF policy on a remote MCP URL."""
    raw = str(url or "").strip()
    scheme = urllib.parse.urlsplit(raw).scheme.lower()
    if scheme != "https":
        raise NetGuardError(f"Remote MCP endpoint must use https:// (got {scheme or 'empty'})", state="rejected")
    return validate_public_url(raw, allow_private=False, resolve_dns=resolve_dns)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate redirect targets before following HTTP 3xx responses."""

    def __init__(self, validator) -> None:
        super().__init__()
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._validator(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_sp = urllib.parse.urlsplit(req.full_url)
            new_sp = urllib.parse.urlsplit(new_req.full_url)
            if (old_sp.scheme.lower(), old_sp.netloc.lower()) != (new_sp.scheme.lower(), new_sp.netloc.lower()):
                for hdr in ("Authorization", "Mcp-Session-Id", "Cookie", "X-API-Key"):
                    new_req.remove_header(hdr)
        return new_req


def _iter_sse_payloads(resp) -> list[dict[str, Any]]:
    """Parse SSE frames (`data:` lines separated by blank lines) into JSON objects."""
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        raw_payload = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw_payload or raw_payload == "[DONE]":
            return
        try:
            parsed = json.loads(raw_payload)
        except ValueError:
            return
        if isinstance(parsed, dict):
            messages.append(parsed)
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    messages.append(item)

    while True:
        raw_line = resp.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
    _flush()
    return messages


def _make_jsonrpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": scrub_credentials(message)},
    }


class RemoteMCPBridge:
    """Thread-safe Streamable HTTP MCP client exposing newline-delimited JSON-RPC over stdio."""

    def __init__(
        self,
        endpoint: str,
        *,
        timeout: float = 45.0,
        auth_bearer_env: str = "",
        validator=validate_remote_mcp_url,
    ) -> None:
        self.endpoint, _ = validator(endpoint)
        self.timeout = max(5.0, float(timeout))
        self.auth_bearer_env = auth_bearer_env.strip()
        self._validator = validator
        self._opener = urllib.request.build_opener(_SafeRedirectHandler(self._validator))
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._session_id: str | None = None
        self._protocol_version: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "web-search-crawl-remote-mcp/1.0",
        }
        with self._state_lock:
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
            if self._protocol_version:
                headers["Mcp-Protocol-Version"] = self._protocol_version
        if self.auth_bearer_env:
            token = os.environ.get(self.auth_bearer_env, "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    def _capture_headers(self, headers_obj) -> None:
        if not headers_obj:
            return
        sid = headers_obj.get("Mcp-Session-Id") or headers_obj.get("mcp-session-id")
        if sid:
            with self._state_lock:
                self._session_id = str(sid).strip()

    def _emit(self, payload: dict[str, Any] | list[Any]) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            sys.stdout.buffer.write(encoded)
            sys.stdout.buffer.flush()

    def send_message(self, msg: dict[str, Any]) -> list[dict[str, Any]]:
        """Forward a single JSON-RPC message over Streamable HTTP and return response objects."""
        msg_id = msg.get("id")
        is_notification = "id" not in msg or msg_id is None
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(msg, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                self._capture_headers(resp.headers)
                status = getattr(resp, "status", 200)
                ctype = str(resp.headers.get("Content-Type", "") or "").lower()
                if status in (202, 204):
                    return []
                if "text/event-stream" in ctype:
                    responses = _iter_sse_payloads(resp)
                else:
                    body = resp.read(16 * 1024 * 1024).decode("utf-8", errors="replace").strip()
                    if not body:
                        return []
                    parsed = json.loads(body)
                    responses = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
                for item in responses:
                    res = item.get("result") if isinstance(item, dict) else None
                    if msg.get("method") == "initialize" and isinstance(res, dict) and res.get("protocolVersion"):
                        with self._state_lock:
                            self._protocol_version = str(res["protocolVersion"])
                return [] if is_notification and not responses else responses
        except urllib.error.HTTPError as exc:
            self._capture_headers(exc.headers)
            raw_err = ""
            with contextlib.suppress(Exception):
                raw_err = exc.read().decode("utf-8", errors="replace").strip()
            if not is_notification and raw_err:
                with contextlib.suppress(ValueError):
                    parsed = json.loads(raw_err)
                    if isinstance(parsed, dict) and "error" in parsed:
                        parsed.setdefault("jsonrpc", "2.0")
                        parsed["id"] = msg_id
                        return [parsed]
            return [] if is_notification else [_make_jsonrpc_error(msg_id, -32000, f"HTTP {exc.code}: {raw_err[:240] or exc.reason}")]
        except (urllib.error.URLError, http.client.HTTPException, NetGuardError, OSError, ValueError) as exc:
            return [] if is_notification else [_make_jsonrpc_error(msg_id, -32000, str(exc))]

    def handle_and_emit(self, msg: dict[str, Any]) -> None:
        try:
            for resp in self.send_message(msg):
                self._emit(resp)
        except Exception as exc:
            msg_id = msg.get("id") if isinstance(msg, dict) else None
            if msg_id is not None:
                self._emit(_make_jsonrpc_error(msg_id, -32000, f"Bridge internal error: {exc}"))

    def serve_stdio(self) -> int:
        initialized = False
        pending: list[concurrent.futures.Future[Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            while True:
                raw_line = sys.stdin.buffer.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    parsed = json.loads(text)
                except ValueError as exc:
                    self._emit(_make_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
                    continue

                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        self._emit(_make_jsonrpc_error(None, -32600, "Invalid JSON-RPC request object"))
                        continue
                    method = item.get("method")
                    is_init_phase = (not initialized) or method == "initialize" or "id" not in item or item.get("id") is None
                    if is_init_phase:
                        self.handle_and_emit(item)
                        if method in {"initialize", "notifications/initialized"}:
                            initialized = True
                    else:
                        pending.append(pool.submit(self.handle_and_emit, item))
            for fut in concurrent.futures.as_completed(pending):
                fut.result()
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bridge a public HTTPS MCP server onto stdio JSON-RPC.")
    parser.add_argument("url", help="Remote HTTPS MCP endpoint URL (for example https://mcp.deepwiki.com/mcp)")
    parser.add_argument("--timeout", type=float, default=45.0, help="HTTP request timeout in seconds (default: 45)")
    parser.add_argument("--auth-bearer-env", default="", help="Optional env var holding Bearer token")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    args = parse_args(argv)
    try:
        bridge = RemoteMCPBridge(args.url, timeout=args.timeout, auth_bearer_env=args.auth_bearer_env)
    except NetGuardError as exc:
        sys.stderr.write(f"Rejected remote MCP URL: {scrub_credentials(str(exc))}\n")
        return 2
    return bridge.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
