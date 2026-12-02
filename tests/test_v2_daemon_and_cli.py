"""TDD tests for Phase 5B-1: Shared SQLite helper, Warm Daemon HTTP/Bearer IPC, and Go thin CLI."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest


def test_shared_sqlite_helper_wal_and_reuse(tmp_path: Path):
    from core.sqlite_util import close_all, connect_wal

    db_path = tmp_path / "sample.db"
    c1 = connect_wal(db_path)
    c2 = connect_wal(db_path)
    assert c1 is c2
    mode = c1.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"
    close_all()


def test_warm_daemon_auth_origin_guard_and_fast_dispatch(tmp_path: Path):
    from daemon.server import WarmDaemon

    state_file = tmp_path / "daemon.json"
    d = WarmDaemon(state_file=state_file, idle_timeout_sec=30.0)
    info = d.start()
    try:
        base = f"http://127.0.0.1:{info['port']}"
        token = info["token"]
        assert state_file.is_file()

        # 1. Missing Bearer token must be rejected with 401
        with pytest.raises(urllib.error.HTTPError) as exc_unauth:
            urllib.request.urlopen(f"{base}/v1/health", timeout=3)
        assert exc_unauth.value.code == 401

        # 2. Evil Origin header must be rejected with 403 (DNS rebinding protection)
        req_evil = urllib.request.Request(
            f"{base}/v1/health",
            headers={
                "Authorization": f"Bearer {token}",
                "Origin": "https://evil.example.com",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as exc_origin:
            urllib.request.urlopen(req_evil, timeout=3)
        assert exc_origin.value.code == 403

        # 3. Authorized local call returns healthy status + zero-cold-start stats
        req_ok = urllib.request.Request(
            f"{base}/v1/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req_ok, timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        assert body["pid"] > 0

        # 4. Dispatch endpoint handles fast local op (hash/ping) over warm daemon
        payload = json.dumps({"op": "ping", "args": {"echo": "v2-fast"}}).encode("utf-8")
        req_op = urllib.request.Request(
            f"{base}/v1/dispatch",
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req_op, timeout=3) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        assert out["ok"] is True
        assert out["result"]["echo"] == "v2-fast"
    finally:
        d.stop()


def test_go_thin_cli_help_and_daemon_ping(tmp_path: Path):
    from core.env import BIN_DIR
    from daemon.server import WarmDaemon

    exe = BIN_DIR / "wsc.exe"
    assert exe.is_file(), f"Expected compiled Go thin CLI at {exe}"

    # 1. Pure local --help runs natively in Go without spawning Python
    res_help = subprocess.run(
        [str(exe), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    assert res_help.returncode == 0
    assert "wsc" in res_help.stdout.lower()

    # 2. Ping against a live daemon via WSC_DAEMON_STATE
    state_file = tmp_path / "daemon.json"
    d = WarmDaemon(state_file=state_file, idle_timeout_sec=30.0)
    d.start()
    try:
        env = dict(__import__("os").environ)
        env["WSC_DAEMON_STATE"] = str(state_file)
        res_ping = subprocess.run(
            [str(exe), "ping"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert res_ping.returncode == 0, res_ping.stderr
        parsed = json.loads(res_ping.stdout)
        assert parsed["ok"] is True
    finally:
        d.stop()
