"""Unit tests for github_mcp_wrapper.py and SSRF-guarded remote_mcp_stdio.py."""

from __future__ import annotations

import http.client
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.net_guard import NetGuardError  # noqa: E402
from scripts import github_mcp_wrapper as gmw  # noqa: E402
from scripts import remote_mcp_stdio as rms  # noqa: E402


def test_github_mcp_wrapper_args_and_token_isolation(monkeypatch, capsys):
    assert gmw.build_command_args([], {}) == ["stdio", "--read-only", "--toolsets", gmw.DEFAULT_TOOLSETS]
    assert gmw.build_command_args(["--version"], {}) == ["--version"]
    assert gmw.build_command_args(["-v"], {}) == ["-v"]
    assert gmw.build_command_args(["--help"], {}) == ["--help"]
    assert gmw.build_command_args(["--help", "--enable-command-logging"], {}) == ["--help"]
    custom = gmw.build_command_args(
        ["--enable-command-logging", "--toolsets=repos,issues"],
        {"GITHUB_MCP_READ_ONLY": "0"},
    )
    assert "--enable-command-logging" not in custom
    assert "--read-only" not in custom
    assert custom == ["stdio", "--toolsets=repos,issues"]

    assert gmw.resolve_github_token({"GH_TOKEN": "mem-only-token"}) == "mem-only-token"

    monkeypatch.setattr(gmw, "_find_gh_cli", lambda: "gh.exe")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="keyring-token-value\n", stderr=""),
    )
    assert gmw.resolve_github_token({}) == "keyring-token-value"
    captured = capsys.readouterr()
    assert "keyring-token-value" not in captured.out + captured.err


def test_remote_mcp_url_validation_rejects_unsafe_targets():
    for bad in (
        "http://mcp.deepwiki.com/mcp",
        "https://localhost/mcp",
        "https://127.0.0.1/mcp",
        "https://169.254.169.254/mcp",
        "https://user:pass@mcp.deepwiki.com/mcp",
    ):
        with pytest.raises(NetGuardError):
            rms.validate_remote_mcp_url(bad, resolve_dns=False)


def test_remote_mcp_sse_parsing_and_session_headers():
    sse_bytes = (
        b": keepalive\n"
        b'data: {"jsonrpc":"2.0","id":1,'
        b'\n'
        b'data: "result":{"protocolVersion":"2024-11-05","capabilities":{}}}\n\n'
        b"data: [DONE]\n\n"
    )
    msgs = rms._iter_sse_payloads(io.BytesIO(sse_bytes))
    assert len(msgs) == 1 and msgs[0]["id"] == 1

    captured_headers: list[dict[str, str]] = []

    class _FakeHeaders(dict):
        def get(self, k, default=None):
            for key, val in self.items():
                if key.lower() == k.lower():
                    return val
            return default

    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
            self.status = status
            self.headers = _FakeHeaders(headers)
            self._bio = io.BytesIO(body)

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def readline(self) -> bytes:
            return self._bio.readline()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    bridge = rms.RemoteMCPBridge("https://mcp.deepwiki.com/mcp", validator=lambda u: (u, ["1.2.3.4"]))

    def fake_open(req, timeout=30.0):
        captured_headers.append(dict(req.header_items()))
        if len(captured_headers) == 1:
            return _FakeResp(
                200,
                {"Content-Type": "text/event-stream", "Mcp-Session-Id": "sess-123"},
                sse_bytes,
            )
        if len(captured_headers) == 2:
            return _FakeResp(202, {"Content-Type": "application/json"}, b"")
        return _FakeResp(
            200,
            {"Content-Type": "application/json"},
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}).encode("utf-8"),
        )

    bridge._opener.open = fake_open  # type: ignore[method-assign]
    r1 = bridge.send_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r1[0]["result"]["protocolVersion"] == "2024-11-05"
    r_noti = bridge.send_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r_noti == []
    r2 = bridge.send_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert r2[0]["id"] == 2
    assert captured_headers[2].get("Mcp-session-id") == "sess-123"
    assert captured_headers[2].get("Mcp-protocol-version") == "2024-11-05"

    def broken_open(req, timeout=30.0):
        raise http.client.IncompleteRead(b'{"partial":')

    bridge._opener.open = broken_open  # type: ignore[method-assign]
    r_err = bridge.send_message({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}})
    assert len(r_err) == 1 and r_err[0]["id"] == 9 and r_err[0]["error"]["code"] == -32000
