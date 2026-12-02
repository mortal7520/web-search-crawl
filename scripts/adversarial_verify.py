#!/usr/bin/env python3
"""Adversarial security, concurrency, DoS, and MCP robustness verification suite."""

from __future__ import annotations

import http.server
import json
import os
import queue
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import (
    APP_ROOT,
    BIN_DIR,
    BROWSERS_DIR,
    CACHE_DIR,
    CONFIG_DIR,
    LOGS_DIR,
    SRC_ROOT,
    STATE_DIR,
    VENV_DIR,
    ensure_utf8_stdio,
)
from core.subproc import BoundedSubprocessError, run_bounded

ensure_utf8_stdio()
PY_EXE = str(VENV_DIR / "Scripts" / "python.exe")


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PLAYWRIGHT_BROWSERS_PATH": str(BROWSERS_DIR / "playwright"),
        "AGENT_REACH_STATE_DIR": str(STATE_DIR / "agent-reach-platforms"),
        "MCPORTER_CONFIG": str(CONFIG_DIR / "mcporter.json"),
        "BROWSER_LAYER_HOME": str(CACHE_DIR / "browser-layer"),
        "CLOAKBROWSER_CACHE_DIR": str(BROWSERS_DIR / "cloakbrowser"),
        "WSC_APP_ROOT": str(APP_ROOT),
        "WSC_SRC_ROOT": str(SRC_ROOT),
        "PATH": f"{BIN_DIR};{VENV_DIR / 'Scripts'};{env.get('PATH', '')}",
    })
    if extra:
        env.update(extra)
    return env


def check_ssrf_and_redirects() -> tuple[bool, dict[str, Any]]:
    from agent_reach.reading import platforms as ar_platforms
    from crawl.engines import http_engine

    vectors = [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://0x7f000001/",
        "http://2130706433/",
        "file:///C:/Windows/win.ini",
        "http://user:pass@example.com/",
    ]
    crawl_hits = {}
    ar_hits = {}
    for v in vectors:
        p = http_engine.run(v, private=False, max_retries=0)
        crawl_hits[v] = {"blocked": not p.ok() and p.error.startswith(("rejected:", "network_policy_rejected:")), "err": p.error}

        try:
            ar_platforms.read(v, via="direct")
            ar_hits[v] = {"blocked": False, "err": "unexpected read success"}
        except ar_platforms.Failure as exc:
            ar_hits[v] = {"blocked": exc.state in ("rejected", "network_policy_rejected"), "state": exc.state}
        except Exception as exc:
            ar_hits[v] = {"blocked": False, "err": f"{type(exc).__name__}: {exc}"}

    # Real HTTP server 302 -> 127.0.0.1/secret redirect check
    secret_hit = {"called": False}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path.startswith("/secret"):
                secret_hit["called"] = True
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"TOP_SECRET")
                return
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{srv.server_address[1]}/secret")
            self.end_headers()

    class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    redirect_blocked = False
    redirect_err = ""
    try:
        port = srv.server_address[1]
        import curl_cffi.requests as cr

        orig_get = cr.get
        orig_getaddrinfo = socket.getaddrinfo

        def _fake_getaddrinfo(host, port_arg, *a, **kw):
            if host == "sim-public.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", int(port_arg or 80)))]
            return orig_getaddrinfo(host, port_arg, *a, **kw)

        def _hop1_local_get(url, **kw):
            if url.startswith("http://sim-public.example/"):
                return orig_get(f"http://127.0.0.1:{port}/redir", **{k: v for k, v in kw.items() if k != "impersonate"})
            return orig_get(url, **kw)

        socket.getaddrinfo = _fake_getaddrinfo  # type: ignore[assignment]
        cr.get = _hop1_local_get  # type: ignore[assignment]
        try:
            rp = http_engine.run("http://sim-public.example/redir", private=False, max_retries=0)
            redirect_blocked = not rp.ok() and rp.error.startswith("network_policy_rejected:") and not secret_hit["called"]
            redirect_err = rp.error
        finally:
            socket.getaddrinfo = orig_getaddrinfo  # type: ignore[assignment]
            cr.get = orig_get  # type: ignore[assignment]
    finally:
        srv.shutdown()
        srv.server_close()

    ok = (
        all(x["blocked"] for x in crawl_hits.values())
        and all(x["blocked"] for x in ar_hits.values())
        and redirect_blocked
    )
    return ok, {
        "crawl_all_blocked": all(x["blocked"] for x in crawl_hits.values()),
        "agent_reach_all_blocked": all(x["blocked"] for x in ar_hits.values()),
        "redirect_302_to_loopback_blocked": redirect_blocked,
        "redirect_err": redirect_err,
        "secret_endpoint_hit": secret_hit["called"],
    }


def check_windows_shell_and_flag_injection() -> tuple[bool, dict[str, Any]]:
    from crawl import crawl as C
    import io
    import contextlib
    import types

    with tempfile.TemporaryDirectory(prefix="wsc-adv-inj-") as td:
        marker = Path(td) / "pwned.txt"
        payload = f'" & echo INJECTED > "{marker}" & "'

        # 1. agent-reach route with shell metacharacter payload
        proc = subprocess.run(
            ["cmd.exe", "/c", "agent-reach.cmd", "route", f"https://example.com/?q={payload}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=_base_env(),
        )
        # 2. cmd_media --exec flag injection + non-http url
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_media = C.cmd_media(types.SimpleNamespace(
                url=f"--exec=echo INJECTED > {marker}",
                captions=False,
                langs="en.*",
                out=None,
                timeout=5,
            ))
        media_out = buf.getvalue()

        # 3. crawl.cmd doc with non-existent injection filename
        proc_doc = subprocess.run(
            ["cmd.exe", "/c", "crawl.cmd", "doc", f"-invalid & echo INJECTED > {marker}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=_base_env(),
        )

        marker_created = marker.exists()
        ok = (
            not marker_created
            and proc.returncode in (0, 1)
            and rc_media == 1
            and "rejected" in media_out.lower()
            and proc_doc.returncode == 1
        )
        return ok, {
            "marker_created": marker_created,
            "route_rc": proc.returncode,
            "media_rc": rc_media,
            "media_rejected": "rejected" in media_out.lower(),
            "doc_rc": proc_doc.returncode,
        }


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    res = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return str(pid) in res.stdout


def check_subproc_dos_kill() -> tuple[bool, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="wsc-adv-dos-") as td:
        pid_file = Path(td) / "grandchild.pid"
        parent_code = (
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(30)\n"
        )
        t0 = time.time()
        timeout_kind = ""
        try:
            run_bounded([PY_EXE, "-c", parent_code], timeout=1.5)
        except BoundedSubprocessError as exc:
            timeout_kind = exc.kind
        elapsed = round(time.time() - t0, 2)
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip()) if pid_file.is_file() else None
        time.sleep(0.2)
        gc_alive = _pid_alive(gc_pid) if gc_pid else False

        noisy_kind = ""
        try:
            run_bounded(
                [PY_EXE, "-c", "import sys\nwhile True:\n sys.stdout.write('A'*4096); sys.stdout.flush()"],
                timeout=10.0,
                max_stdout=8192,
                max_total=16384,
            )
        except BoundedSubprocessError as exc:
            noisy_kind = exc.kind

        ok = timeout_kind == "timeout" and elapsed < 6.0 and not gc_alive and noisy_kind == "output_limit"
        return ok, {
            "timeout_kind": timeout_kind,
            "elapsed_sec": elapsed,
            "grandchild_pid": gc_pid,
            "grandchild_still_alive": gc_alive,
            "noisy_kind": noisy_kind,
        }


def check_multiprocess_state_contention() -> tuple[bool, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="wsc-adv-state-") as td:
        worker_code = (
            "import sys\n"
            "from agent_reach.reading.state import State\n"
            "st = State()\n"
            "for _ in range(15):\n"
            "    st.record('search', 'github', 'read_ok', 0.01)\n"
        )
        env = _base_env({"XDG_STATE_HOME": td})
        env.pop("AGENT_REACH_STATE_DIR", None)
        procs = [
            subprocess.Popen([PY_EXE, "-c", worker_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _ in range(8)
        ]
        rcs = [p.wait(timeout=30) for p in procs]
        metrics_path = Path(td) / "agent-reach-platforms" / "metrics.json"
        data = json.loads(metrics_path.read_text(encoding="utf-8"))
        count = (data.get("counts") or {}).get("search:github:read_ok")
        ok = all(r == 0 for r in rcs) and count == 120
        return ok, {"worker_exit_codes": rcs, "expected": 120, "actual": count}


def check_fake_200_cloudflare() -> tuple[bool, dict[str, Any]]:
    import asyncio
    from crawl import mcp_server as cm
    from crawl.crawl import Page
    from crawl.models import looks_challenged

    cf_html = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><div id='cf-turnstile'></div><script src='/cdn-cgi/challenge-platform/h/b'></script>"
        "Checking if the site connection is secure</body></html>"
    )
    det = looks_challenged(200, cf_html, "Checking if the site connection is secure")

    orig_fetch = cm.C.fetch
    try:
        cm.C.fetch = lambda *a, **kw: Page(
            url="https://example.com/",
            status=200,
            engine="http",
            title="Just a moment...",
            html=cf_html,
            text="Checking if the site connection is secure",
            markdown="Checking if the site connection is secure",
        )
        raw = asyncio.run(cm.crawl_fetch("https://example.com/"))
        env = json.loads(raw.split("\n\n", 1)[0])
        mcp_flagged = bool(env.get("challenged")) and (env.get("ok") is False)
    finally:
        cm.C.fetch = orig_fetch

    return det and mcp_flagged, {"looks_challenged": det, "mcp_flagged_challenged": mcp_flagged}


class _StdioFuzzClient:
    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(SRC_ROOT),
            env=_base_env(),
        )
        self._q: queue.Queue[str | None] = queue.Queue()
        self._t = threading.Thread(target=self._pump, daemon=True)
        self._t.start()
        self._next_id = 1

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        try:
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    self._q.put(None)
                    return
                self._q.put(line)
        except Exception:
            self._q.put(None)

    def rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> dict[str, Any]:
        assert self.proc.stdin is not None
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if notify:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
            return {}
        rid = self._next_id
        self._next_id += 1
        msg["id"] = rid
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        end = time.time() + 25.0
        while time.time() < end:
            try:
                line = self._q.get(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                break
            if line is None:
                break
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if obj.get("id") == rid:
                return obj
        raise TimeoutError(f"MCP fuzz rpc {method} id={rid} timed out")

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def check_mcp_fuzzing() -> tuple[bool, dict[str, Any]]:
    report: dict[str, Any] = {}

    # 1. crawl-kit MCP fuzz
    ck = _StdioFuzzClient([PY_EXE, str(SRC_ROOT / "crawl" / "mcp_server.py")])
    try:
        ck.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "fuzz", "version": "1"}})
        ck.rpc("notifications/initialized", {}, notify=True)
        r1 = ck.rpc("tools/call", {"name": "crawl_fetch", "arguments": {"url": "https://example.com/", "engine": "bogus_engine"}})
        r2 = ck.rpc("tools/call", {"name": "crawl_fetch", "arguments": {"url": "file:///C:/Windows/win.ini"}})
        r3 = ck.rpc("tools/call", {"name": "crawl_fetch", "arguments": {"url": ""}})
        r4 = ck.rpc("tools/call", {"name": "crawl_fetch", "arguments": {"url": "https://example.com/", "max_chars": 999999999}})
        r5 = ck.rpc("tools/call", {"name": "__nonexistent_tool__", "arguments": {}})
        alive = ck.rpc("tools/list", {})
        tools = [t["name"] for t in (alive.get("result") or {}).get("tools", [])]

        def _ck_failed(resp: dict[str, Any]) -> bool:
            if "error" in resp:
                return True
            res = resp.get("result") or {}
            if res.get("isError"):
                return True
            txt = ((res.get("content") or [{}])[0]).get("text", "")
            first = txt.split("\n\n", 1)[0]
            try:
                return json.loads(first).get("ok") is False
            except ValueError:
                return False

        report["crawl_kit"] = {
            "bogus_engine_rejected": _ck_failed(r1),
            "file_scheme_rejected": _ck_failed(r2),
            "empty_url_rejected": _ck_failed(r3),
            "oversized_max_chars_bounded": "error" not in r4,
            "unknown_tool_rejected": "error" in r5 or (r5.get("result") or {}).get("isError") is True,
            "still_alive_tools": len(tools),
        }
    finally:
        ck.close()

    # 2. agent-reach MCP fuzz
    ar = _StdioFuzzClient([PY_EXE, "-m", "agent_reach.integrations.mcp_server"])
    try:
        ar.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "fuzz", "version": "1"}})
        ar.rpc("notifications/initialized", {}, notify=True)
        a1 = ar.rpc("tools/call", {"name": "read_url", "arguments": {"url": "file:///C:/Windows/win.ini"}})
        a2 = ar.rpc("tools/call", {"name": "search", "arguments": {"query": "test", "platform": "__invalid_platform__"}})
        a3 = ar.rpc("tools/call", {"name": "read_url", "arguments": {"url": "https://example.com/", "max_chars": 999999999}})
        a4 = ar.rpc("tools/call", {"name": "__nonexistent_tool__", "arguments": {}})
        alive_ar = ar.rpc("tools/list", {})
        ar_tools = [t["name"] for t in (alive_ar.get("result") or {}).get("tools", [])]

        def _ar_rejected(resp: dict[str, Any]) -> bool:
            if "error" in resp:
                return True
            res = resp.get("result") or {}
            if res.get("isError"):
                return True
            txt = ((res.get("content") or [{}])[0]).get("text", "")
            return "error" in txt.lower() or "rejected" in txt.lower() or "invalid" in txt.lower()

        report["agent_reach"] = {
            "file_scheme_rejected": _ar_rejected(a1),
            "invalid_platform_rejected": _ar_rejected(a2),
            "oversized_max_chars_rejected": _ar_rejected(a3),
            "unknown_tool_rejected": _ar_rejected(a4),
            "still_alive_tools": len(ar_tools),
        }
    finally:
        ar.close()

    ok = (
        report["crawl_kit"]["bogus_engine_rejected"]
        and report["crawl_kit"]["file_scheme_rejected"]
        and report["crawl_kit"]["empty_url_rejected"]
        and report["crawl_kit"]["unknown_tool_rejected"]
        and report["crawl_kit"]["still_alive_tools"] == 10
        and report["agent_reach"]["file_scheme_rejected"]
        and report["agent_reach"]["invalid_platform_rejected"]
        and report["agent_reach"]["oversized_max_chars_rejected"]
        and report["agent_reach"]["unknown_tool_rejected"]
        and report["agent_reach"]["still_alive_tools"] == 7
    )
    return ok, report


def check_browser_cdp_origin_guard() -> tuple[bool, dict[str, Any]]:
    import base64
    from browser.browser_layer import best

    b_default = best(headless=True, profile="adv-default", fresh=True)
    try:
        default_off = b_default.cdp_port is None
    finally:
        b_default.close()

    b_cdp = best(headless=True, enable_cdp=True, profile="adv-cdp", fresh=True)
    http_cors_absent = False
    ws_evil_status = ""
    ws_local_status = ""
    ws_no_origin_status = ""
    port = b_cdp.cdp_port
    try:
        if port:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/json/version",
                headers={"Origin": "https://evil.example"},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                http_cors_absent = r.headers.get("Access-Control-Allow-Origin") is None
                ws_url = json.loads(r.read().decode("utf-8"))["webSocketDebuggerUrl"]
            ws_path = "/" + ws_url.split("/", 3)[3]

            def _ws_probe(origin: str | None) -> str:
                s = socket.create_connection(("127.0.0.1", port), timeout=5)
                try:
                    key = base64.b64encode(os.urandom(16)).decode("ascii")
                    lines = [
                        f"GET {ws_path} HTTP/1.1",
                        f"Host: 127.0.0.1:{port}",
                        "Upgrade: websocket",
                        "Connection: Upgrade",
                        f"Sec-WebSocket-Key: {key}",
                        "Sec-WebSocket-Version: 13",
                    ]
                    if origin is not None:
                        lines.append(f"Origin: {origin}")
                    s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
                    return s.recv(1024).decode("utf-8", "replace").splitlines()[0]
                finally:
                    s.close()

            ws_evil_status = _ws_probe("https://evil.example")
            ws_local_status = _ws_probe("http://127.0.0.1")
            ws_no_origin_status = _ws_probe(None)
    finally:
        b_cdp.close()
        import shutil
        from browser.browser_layer import PROFILE_ROOT
        for prof_name in ("fpchromium-adv-default", "fpchromium-adv-cdp"):
            shutil.rmtree(PROFILE_ROOT / prof_name, ignore_errors=True)

    ok = (
        default_off
        and bool(port)
        and http_cors_absent
        and "403" in ws_evil_status
        and "101" in ws_local_status
        and "101" in ws_no_origin_status
    )
    return ok, {
        "default_cdp_port_is_none": default_off,
        "explicit_cdp_port": port,
        "http_cors_header_absent": http_cors_absent,
        "ws_evil_origin_status": ws_evil_status,
        "ws_local_origin_status": ws_local_status,
        "ws_no_origin_status": ws_no_origin_status,
    }


def check_p0_mcp_containment_and_cdp_block() -> tuple[bool, dict[str, Any]]:
    ck = _StdioFuzzClient([PY_EXE, str(SRC_ROOT / "crawl" / "mcp_server.py")])
    try:
        ck.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "p0check", "version": "1"}})
        ck.rpc("notifications/initialized", {}, notify=True)
        r_env = ck.rpc("tools/call", {"name": "crawl_doc", "arguments": {"src": r"D:\Apps\WebSearchCrawl\config\.env"}})
        r_cdp = ck.rpc("tools/call", {"name": "crawl_browser_audit", "arguments": {"url": "https://example.com/", "engine": "cdp"}})
        r_file = ck.rpc("tools/call", {"name": "crawl_browser_audit", "arguments": {"url": "file:///C:/Windows/win.ini", "engine": "best"}})
        r_out = ck.rpc("tools/call", {"name": "crawl_site", "arguments": {"seed": "https://example.com/", "out_dir": r"D:\Apps\WebSearchCrawl\state"}})

        def _is_rejected(resp: dict[str, Any]) -> bool:
            txt = (((resp.get("result") or {}).get("content") or [{}])[0]).get("text", "")
            first = txt.split("\n\n", 1)[0]
            try:
                obj = json.loads(first)
                return obj.get("ok") is False and "rejected" in str(obj.get("state", ""))
            except ValueError:
                return False

        detail = {
            "crawl_doc_env_rejected": _is_rejected(r_env),
            "crawl_browser_audit_cdp_rejected": _is_rejected(r_cdp),
            "crawl_browser_audit_file_rejected": _is_rejected(r_file),
            "crawl_site_out_dir_escape_rejected": _is_rejected(r_out),
        }
    finally:
        ck.close()

    ar = _StdioFuzzClient([PY_EXE, "-m", "agent_reach.integrations.mcp_server"])
    try:
        ar.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "p0check", "version": "1"}})
        ar.rpc("notifications/initialized", {}, notify=True)
        r_off = ar.rpc(
            "tools/call",
            {
                "name": "research",
                "arguments": {
                    "plan": {
                        "schema_version": 2,
                        "questions": [{"id": "q1", "text": "test"}],
                        "offload_dir": r"D:\Apps\WebSearchCrawl\config",
                    }
                },
            },
        )
        r_mem = ar.rpc(
            "tools/call",
            {
                "name": "research",
                "arguments": {
                    "plan": {
                        "schema_version": 2,
                        "questions": [{"id": "q1", "text": "test"}],
                        "memory_dir": r"D:\Apps\WebSearchCrawl\config",
                    }
                },
            },
        )

        def _ar_rejected(resp: dict[str, Any]) -> bool:
            txt = (((resp.get("result") or {}).get("content") or [{}])[0]).get("text", "")
            try:
                return json.loads(txt).get("state") == "rejected"
            except ValueError:
                return False

        detail["agent_reach_research_offload_escape_rejected"] = _ar_rejected(r_off)
        detail["agent_reach_research_memory_escape_rejected"] = _ar_rejected(r_mem)
    finally:
        ar.close()

    return all(detail.values()), detail


def check_new_tools_and_opencli_wrapper() -> tuple[bool, dict[str, Any]]:
    import hashlib
    import re
    from scripts import opencli_wrapper as ow

    # 1. Shell metacharacter injection tests on new wrappers
    with tempfile.TemporaryDirectory(prefix="wsc-adv-newcli-") as td:
        marker = Path(td) / "pwned_new.txt"
        payload = f'" & echo INJECTED > "{marker}" & "'
        for cmd_name, arg1 in (("zhihu.cmd", "--help"), ("defuddle.cmd", "--version")):
            subprocess.run(
                ["cmd.exe", "/c", cmd_name, arg1, payload],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                env=_base_env(),
            )
        shell_injection_blocked = not marker.exists()

    # 2. WSC_OPENCLI_AUTO_LAUNCH=0 must never spawn Chrome or open tabs in user's Chrome
    pids_before = ow._chrome_pids()
    env_no_launch = _base_env({"WSC_OPENCLI_AUTO_LAUNCH": "0", "OPENCLI_BROWSER_CONNECT_TIMEOUT": "1"})
    proc_nl = subprocess.run(
        [PY_EXE, str(SRC_ROOT / "scripts" / "opencli_wrapper.py"), "--profile", "__nonexistent_adv_test__", "zhihu", "whoami"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env_no_launch,
    )
    pids_after = ow._chrome_pids()
    no_auto_launch_spawn = (
        "[opencli-wrapper] launching Chrome" not in (proc_nl.stderr or "")
        and (bool(pids_before) or not pids_after)
    )

    # 3. Pinchtab & GitHub MCP binary SHA-256 verification
    expected_pinchtab_sha = "387e6d49b70fe6e82247391275123abe45922bebcb6f6316f3837413661e8703"
    pinchtab_path = BIN_DIR / "pinchtab.exe"
    actual_sha = hashlib.sha256(pinchtab_path.read_bytes()).hexdigest().lower() if pinchtab_path.is_file() else ""
    pinchtab_sha_ok = actual_sha == expected_pinchtab_sha

    expected_ghmcp_sha = "69f1ad367f0404e6e193520b18821f49e7d6eb4a3dfad8288cc6b12ca826a3e4"
    ghmcp_path = BIN_DIR / "github-mcp-server.exe"
    actual_gh_sha = hashlib.sha256(ghmcp_path.read_bytes()).hexdigest().lower() if ghmcp_path.is_file() else ""
    github_mcp_sha_ok = actual_gh_sha == expected_ghmcp_sha

    proc_ghv = subprocess.run(
        ["cmd.exe", "/c", "github-mcp.cmd", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        env=_base_env(),
    )
    github_mcp_version_ok = proc_ghv.returncode == 0 and "2.3.0" in (proc_ghv.stdout or "")

    # 3b. Remote MCP SSRF bridge must reject http:// and cloud metadata URLs before network I/O
    ssrf_rc_results: list[int] = []
    for bad_url in ("http://127.0.0.1:8080/mcp", "https://169.254.169.254/mcp"):
        proc_bad = subprocess.run(
            [PY_EXE, str(SRC_ROOT / "scripts" / "remote_mcp_stdio.py"), bad_url],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=_base_env(),
        )
        ssrf_rc_results.append(proc_bad.returncode)
    remote_mcp_ssrf_blocked = ssrf_rc_results == [2, 2]

    # 3c. agent-reach local CLI fallback must strictly block LinkedIn and expose read-only manifest commands only
    ar_path = str(SRC_ROOT / "search" / "agent-reach")
    if ar_path not in sys.path:
        sys.path.insert(0, ar_path)
    from agent_reach.reading import local_cli_fallback as _lcf
    manifest_map = _lcf._load_opencli_search_manifest()
    local_cli_linkedin_blocked = (
        _lcf.resolve_opencli_site("linkedin") is None
        and _lcf.resolve_opencli_site("linkedin-learning") is None
        and _lcf.resolve_opencli_site("web", site="linkedin.com") is None
        and "linkedin" not in manifest_map
        and "linkedin-learning" not in manifest_map
        and bool(manifest_map)
        and all(v.get("access") == "read" for v in manifest_map.values())
    )

    # 4. Core venv isolation check (no uv-tool CLI packages leaked into core venv; ddgs is a documented L1 library + isolated uv-tool CLI)
    site_pkg = VENV_DIR / "Lib" / "site-packages"
    forbidden_pkgs = ("bili", "bilibili_cli", "boss_agent_cli", "xiaohongshu_cli")
    leaked_in_venv = [
        p.name
        for p in (site_pkg.iterdir() if site_pkg.is_dir() else [])
        if any(p.name.lower() == f or p.name.lower().startswith(f + "-") for f in forbidden_pkgs)
    ]
    venv_isolated_ok = len(leaked_in_venv) == 0
    ddgs_uv_tool_ok = (APP_ROOT / "uv-tools" / "ddgs").is_dir()

    # 5. Secret-leak pattern scan across docs, wrapper scripts, and synced global configs/rules
    home = Path.home()
    scan_paths = [
        SRC_ROOT / "README.md",
        SRC_ROOT / "ARCHITECTURE.md",
        SRC_ROOT / "UPSTREAM-REUSE.md",
        SRC_ROOT / "skill" / "SKILL.md",
        SRC_ROOT / "skill" / "references" / "search.md",
        SRC_ROOT / "skill" / "references" / "dev.md",
        SRC_ROOT / "skill" / "references" / "social.md",
        SRC_ROOT / "skill" / "references" / "opencli-sites.md",
        SRC_ROOT / "scripts" / "sync_mcp_and_skills.py",
        SRC_ROOT / "scripts" / "opencli_wrapper.py",
        SRC_ROOT / "scripts" / "github_mcp_wrapper.py",
        SRC_ROOT / "scripts" / "remote_mcp_stdio.py",
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".codex" / "config.toml",
        home / ".claude.json",
        home / ".codex" / "AGENTS.md",
        home / ".claude" / "CLAUDE.md",
        SRC_ROOT.parent / "AGENTS.md",
        home / ".gemini" / "config" / "plugins" / "web-search-crawl-default" / "rules" / "AGENTS.md",
    ]
    secret_patterns = (
        re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
        re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
        re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
        re.compile(r"(?:auth_token|web_session)['\"]?\s*[:=]\s*['\"]?[0-9a-f]{24,}", re.I),
        re.compile(r"ct0['\"]?\s*[:=]\s*['\"]?[0-9a-f]{32,}", re.I),
        re.compile(r"-----BEGIN (?:RSA|OPENSSH|EC|PRIVATE) KEY-----"),
    )
    leak_hits: list[str] = []
    for sp in scan_paths:
        if not sp.is_file():
            continue
        txt = sp.read_text(encoding="utf-8", errors="replace")
        for pat in secret_patterns:
            if pat.search(txt):
                leak_hits.append(f"{sp.name}:{pat.pattern}")
    no_secret_leaks = len(leak_hits) == 0

    detail = {
        "shell_injection_blocked": shell_injection_blocked,
        "no_auto_launch_spawn": no_auto_launch_spawn,
        "pinchtab_sha256_ok": pinchtab_sha_ok,
        "github_mcp_sha256_ok": github_mcp_sha_ok,
        "github_mcp_version_ok": github_mcp_version_ok,
        "remote_mcp_ssrf_blocked": remote_mcp_ssrf_blocked,
        "local_cli_linkedin_blocked": local_cli_linkedin_blocked,
        "venv_isolated_ok": venv_isolated_ok,
        "ddgs_uv_tool_ok": ddgs_uv_tool_ok,
        "leaked_in_venv": leaked_in_venv,
        "no_secret_leaks": no_secret_leaks,
        "leak_hits": leak_hits,
    }
    return all((
        shell_injection_blocked,
        no_auto_launch_spawn,
        pinchtab_sha_ok,
        github_mcp_sha_ok,
        github_mcp_version_ok,
        remote_mcp_ssrf_blocked,
        local_cli_linkedin_blocked,
        venv_isolated_ok,
        ddgs_uv_tool_ok,
        no_secret_leaks,
    )), detail


def main() -> int:
    checks = [
        ("ssrf_and_302_redirect_guard", check_ssrf_and_redirects),
        ("windows_shell_and_flag_injection", check_windows_shell_and_flag_injection),
        ("subproc_dos_tree_kill", check_subproc_dos_kill),
        ("multiprocess_state_contention", check_multiprocess_state_contention),
        ("fake_200_cloudflare_challenge", check_fake_200_cloudflare),
        ("mcp_stdio_fuzzing", check_mcp_fuzzing),
        ("browser_cdp_default_off_and_origin_guard", check_browser_cdp_origin_guard),
        ("p0_mcp_containment_and_cdp_block", check_p0_mcp_containment_and_cdp_block),
        ("new_tools_and_opencli_wrapper_adversarial", check_new_tools_and_opencli_wrapper),
    ]
    rows: list[dict[str, Any]] = []
    for name, fn in checks:
        t0 = time.time()
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, {"error": f"{type(exc).__name__}: {exc}"}
        ms = int((time.time() - t0) * 1000)
        rows.append({"name": name, "ok": bool(ok), "ms": ms, "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name} ({ms} ms)")

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = LOGS_DIR / "adversarial-report.json"
    summary = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "passed": sum(1 for r in rows if r["ok"]),
        "failed": sum(1 for r in rows if not r["ok"]),
        "total": len(rows),
        "ok": all(r["ok"] for r in rows),
        "results": rows,
    }
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nAdversarial report -> {out_path} (passed={summary['passed']}/{summary['total']}, failed={summary['failed']})")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
