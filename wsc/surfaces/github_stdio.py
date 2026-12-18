"""Negotiate GitHub's native legacy catalog for mixed-era proxy clients."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import psutil


def shared_proxy() -> bool:
    """Recognize a direct mcp-proxy parent, including the Windows venv launcher."""
    try:
        parent = psutil.Process().parent()
        if parent and os.name == "nt" and os.path.samefile(parent.exe(), sys.executable):
            parent = parent.parent()
        return bool(parent and parent.name().lower() in {"mcp-proxy", "mcp-proxy.exe"})
    except (psutil.Error, OSError):
        return False


def _legacy_discovery(line: bytes) -> bytes | None:
    """Advertise handshake-only stdio to a proxy sharing one catalog across eras."""
    try:
        msg = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or msg.get("method") != "server/discover":
        return None
    if type(msg.get("id")) not in (int, str):
        return None
    return json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                       "error": {"code": -32601, "message": "Method not found"}}).encode() + b"\n"


def _forward(source, child, client) -> None:
    # Read one bounded line only. All subsequent traffic, including pipelined
    # messages and opaque tool arguments, stays byte-for-byte unchanged.
    first = source.readline(65536)
    reply = _legacy_discovery(first) if first.endswith(b"\n") else None
    if reply:
        client.write(reply)
        client.flush()
    else:
        child.write(first)
        child.flush()
    while chunk := source.read1(65536):
        child.write(chunk)
        child.flush()


def proxy_stdio(cmd: list[str], env: dict[str, str]) -> int:
    # Let GitHub register its own legacy tools and produce matching results.
    # A private input buffer avoids holding the interpreter stdin lock at exit.
    with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE) as proc:
        assert proc.stdin is not None
        pipe = proc.stdin
        # The pump owns the write end, including when GitHub exits first.
        proc.stdin = None

        def forward() -> None:
            try:
                with pipe, os.fdopen(os.dup(sys.stdin.fileno()), "rb") as source:
                    _forward(source, pipe, sys.stdout.buffer)
            except OSError:
                return

        threading.Thread(target=forward, daemon=True).start()
        return proc.wait()
