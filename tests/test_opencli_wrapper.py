"""Unit tests for scripts/opencli_wrapper.py (fast, offline, zero real browser launches)."""

from __future__ import annotations

import http.server
import json
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import find_opencli_js  # noqa: E402
from scripts import opencli_wrapper as ow  # noqa: E402


def _manifest_path() -> Path:
    opencli_js = find_opencli_js()
    assert opencli_js is not None
    p = Path(opencli_js).resolve().parents[2] / "cli-manifest.json"
    assert p.is_file()
    return p


def test_command_needs_browser_non_browser_cases():
    manifest = _manifest_path()
    for args in (
        [],
        ["--help"],
        ["-V"],
        ["zhihu", "--help"],
        ["zhihu", "-h"],
        ["list", "zhihu"],
        ["doctor"],
        ["daemon", "status"],
        ["zhihu"],
        ["zhihu", "nonexistent-subcommand-xyz"],
        ["zhihu", "-f", "json", "nonexistent-subcommand-xyz"],
    ):
        assert ow.command_needs_browser(args, manifest) is False, f"unexpected browser=True for {args}"

    items = json.loads(manifest.read_text(encoding="utf-8"))
    headless_cmds = [[x["site"], x["name"]] for x in items if x.get("browser") is False][:2]
    assert len(headless_cmds) == 2
    for args in headless_cmds:
        assert ow.command_needs_browser(args, manifest) is False, f"headless cmd triggered browser: {args}"


def test_command_needs_browser_true_cases():
    manifest = _manifest_path()
    for args in (
        ["zhihu", "hot"],
        ["weibo", "hot"],
        ["douyin", "whoami"],
        ["tiktok", "explore"],
        ["--profile", "Default", "zhihu", "search", "AI"],
        ["--profile=Default", "weibo", "search", "AI"],
        ["zhihu", "-f", "table", "hot"],
        ["zhihu", "--window", "background", "search", "AI"],
        ["--profile", "Default", "weibo", "-f", "md", "hot"],
        ["douyin", "--trace", "on", "whoami"],
        ["browser", "state"],
        ["auth", "status"],
    ):
        assert ow.command_needs_browser(args, manifest) is True, f"expected browser=True for {args}"


def test_auto_launch_disabled_skips_browser_ready(monkeypatch):
    called = {"ensure": False, "run_args": None}

    def fake_ensure(*a, **kw):
        called["ensure"] = True
        return False, None, set()

    def fake_run(node_exe: str, opencli_js: str, args: list[str]) -> int:
        called["run_args"] = args
        return 0

    monkeypatch.setenv("WSC_OPENCLI_AUTO_LAUNCH", "0")
    monkeypatch.setattr(ow, "ensure_browser_ready", fake_ensure)
    monkeypatch.setattr(ow, "_run_node_opencli", fake_run)
    rc = ow.main(["zhihu", "hot"])
    assert rc == 0
    assert called["ensure"] is False
    assert called["run_args"] == ["zhihu", "hot"]


def test_graceful_close_refuses_preexisting_chrome(monkeypatch):
    killed: list[list[str]] = []
    monkeypatch.setattr(ow, "_run_taskkill", lambda args: killed.append(args))
    ow._graceful_close_chrome(999999, {12345})
    assert killed == []


def test_cold_launch_and_graceful_close_with_real_http_and_subprocess(monkeypatch):
    state = {"connected": False}
    holder: dict[str, subprocess.Popen[str]] = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            payload = json.dumps({"extensionConnected": state["connected"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    real_popen = subprocess.Popen

    def fake_popen(cmd, **kw):
        if cmd and str(cmd[0]) != sys.executable:
            return real_popen(cmd, **kw)
        assert any(str(a).startswith("--profile-directory=Default") for a in cmd)
        proc = real_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        holder["proc"] = proc
        state["connected"] = True
        return proc

    def dummy_pids(chrome_exe=None):
        p = holder.get("proc")
        return {p.pid} if p is not None and p.poll() is None else set()

    try:
        port = srv.server_address[1]
        monkeypatch.setattr(ow, "_DAEMON_STATUS_URL", f"http://127.0.0.1:{port}/status")
        monkeypatch.setattr(ow, "find_chrome", lambda: sys.executable)
        monkeypatch.setattr(ow, "_chrome_pids", dummy_pids)
        monkeypatch.setattr(ow.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(ow, "_GRACEFUL_WAIT_S", 0.35)
        monkeypatch.setattr(ow, "_RETRY_GRACEFUL_WAIT_S", 0.35)
        monkeypatch.setattr(ow, "_FORCE_WAIT_S", 2.0)

        launched, pid, pids_before = ow.ensure_browser_ready("node", "opencli.js", is_default_desktop=False)
        assert launched is True
        assert pid is not None and pid == holder["proc"].pid
        assert pids_before == set()
        assert holder["proc"].poll() is None

        ow._graceful_close_chrome(pid, pids_before, sys.executable)
        assert holder["proc"].poll() is not None
        assert dummy_pids() == set()
    finally:
        proc = holder.get("proc")
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        srv.shutdown()
        srv.server_close()
