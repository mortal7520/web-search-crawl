"""L5 Warm Keep-Alive Loopback Daemon (`127.0.0.1` only, Bearer token with ACL/0600 hardening, proxy-bypass loopback client, thread-local stdio, 120s idle auto-exit)."""

from __future__ import annotations

import contextlib
import ctypes
import hmac
import http.server
import io
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from wsc import __version__
from wsc.kernel.config import SRC_ROOT, STATE_DIR, file_lock, run_cmd
from wsc.kernel.net_guard import register_runtime_secret

DAEMON_PROTOCOL_VERSION = 2

DAEMON_SAFE_COMMANDS = frozenset({
    "fetch",
    "read",
    "map",
    "apis",
    "extract",
    "search",
    "research",
    "memory",
    "tree",
    "graph",
    "watch",
    "warc",
    "llms",
    "platforms",
    "modules",
    "doctor",
    "audit",
    "canary",
    "bench",
})
_MAX_BODY_BYTES = 256 * 1024
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SPAWNED_DAEMONS: list[subprocess.Popen[Any]] = []
_SPAWNED_LOCK = threading.Lock()


def _reap_spawned() -> None:
    """Poll and discard completed background daemon handles so `_SPAWNED_DAEMONS` never leaks."""
    with _SPAWNED_LOCK:
        alive: list[subprocess.Popen[Any]] = []
        for proc in _SPAWNED_DAEMONS:
            if proc.poll() is None:
                alive.append(proc)
        _SPAWNED_DAEMONS[:] = alive


def default_state_file() -> Path:
    """Use OS-separated state filenames so Windows and WSL never collide on shared D:/Apps state."""
    return (STATE_DIR / ("daemon.win.json" if os.name == "nt" else "daemon.posix.json")).resolve()


class _ThreadLocalStream:
    """Route `sys.stdout`/`sys.stderr` writes to the calling thread's buffer so lingering daemon threads never corrupt a client's response."""

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback
        self._local = threading.local()

    def set_buffer(self, buf: io.StringIO | None) -> None:
        self._local.buf = buf

    def _target(self) -> Any:
        return getattr(self._local, "buf", None) or self._fallback

    def write(self, s: str) -> int:
        return self._target().write(s)

    def flush(self) -> None:
        self._target().flush()

    def isatty(self) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            handle = k32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD(0)
                if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _restrict_windows_acl(path: Path) -> None:
    """Tighten NTFS DACL to current user + SYSTEM before sensitive token bytes are written."""
    if os.name != "nt":
        return
    user = (os.environ.get("USERNAME") or "").strip()
    dom = (os.environ.get("USERDOMAIN") or "").strip()
    principal = f"{dom}\\{user}" if (dom and user) else user
    if not principal:
        return
    with contextlib.suppress(Exception):
        run_cmd(["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(F)", "*S-1-5-18:(F)"], timeout=5.0)


def _write_state_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{secrets.token_hex(6)}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    if os.name == "posix":
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
    else:
        # Create empty file, lock down NTFS DACL BEFORE writing the Bearer token, then replace atomically
        tmp.write_bytes(b"")
        _restrict_windows_acl(tmp)
        tmp.write_bytes(raw)
    tmp.replace(path)


def _read_state(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _http_call(port: int, token: str, method: str, endpoint: str, payload: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any]:
    """Call loopback daemon strictly bypassing `HTTP_PROXY` / Windows WinINet proxy."""
    url = f"http://127.0.0.1:{int(port)}{endpoint}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))


class WarmDaemonServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, *, token: str, idle_sec: float = 120.0, state_file: Path | None = None) -> None:
        self.token = token
        self.idle_sec = max(1.0, float(idle_sec))
        self.state_file = state_file or default_state_file()
        self.started_at = time.monotonic()
        self.last_activity = time.monotonic()
        self.request_count = 0
        self._in_flight = 0
        self._shutting_down = False
        self._run_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._out_proxy: _ThreadLocalStream | None = None
        self._err_proxy: _ThreadLocalStream | None = None
        super().__init__(("127.0.0.1", int(port)), _DaemonHandler)

    def begin_shutdown(self) -> None:
        with self._meta_lock:
            self._shutting_down = True

    def try_admit_request(self) -> bool:
        with self._meta_lock:
            if self._shutting_down:
                return False
            self._in_flight += 1
            self.request_count += 1
            self.last_activity = time.monotonic()
            return True

    def touch(self, delta_flight: int = 0, inc_req: bool = False) -> None:
        with self._meta_lock:
            self._in_flight = max(0, self._in_flight + delta_flight)
            if inc_req:
                self.request_count += 1
            self.last_activity = time.monotonic()

    def in_flight_count(self) -> int:
        with self._meta_lock:
            return self._in_flight

    def is_idle_expired(self) -> bool:
        with self._meta_lock:
            if self._in_flight == 0 and (time.monotonic() - self.last_activity) >= self.idle_sec:
                self._shutting_down = True
                return True
            return False

    def execute_cli(self, argv: list[str], cwd: str | None = None) -> dict[str, Any]:
        from wsc.surfaces.cli import _build_parser, main as cli_main

        if not argv or not isinstance(argv[0], str) or argv[0] not in DAEMON_SAFE_COMMANDS:
            return {"ok": False, "rc": 2, "stdout": "", "stderr": f"command not permitted on warm daemon: {argv[:1]}"}
        if argv[0] == "memory":
            # Use the real argparse parser so flags before/after `ingest`, abbreviations, or empty `""` never diverge from CLI!
            try:
                ns = _build_parser().parse_args(list(argv))
                if getattr(ns, "action", None) == "ingest" and not str(getattr(ns, "arg", None) or "").strip():
                    return {"ok": False, "rc": 2, "stdout": "", "stderr": "memory ingest via stdin must run directly"}
            except SystemExit:
                pass
        if cwd:
            target = Path(cwd)
            if not target.is_dir():
                return {"ok": False, "rc": 2, "stdout": "", "stderr": f"cwd does not exist: {cwd}"}

        with self._run_lock:
            old_cwd = os.getcwd()
            out_buf, err_buf = io.StringIO(), io.StringIO()
            rc = 0
            try:
                if cwd:
                    os.chdir(cwd)
                if self._out_proxy is not None and self._err_proxy is not None:
                    self._out_proxy.set_buffer(out_buf)
                    self._err_proxy.set_buffer(err_buf)
                try:
                    rc = int(cli_main(list(argv)))
                except SystemExit as exc:
                    rc = int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
                except Exception as exc:
                    rc = 1
                    err_buf.write(f"{type(exc).__name__}: {exc}\n")
            finally:
                if self._out_proxy is not None and self._err_proxy is not None:
                    self._out_proxy.set_buffer(None)
                    self._err_proxy.set_buffer(None)
                with contextlib.suppress(OSError):
                    os.chdir(old_cwd)
        return {"ok": rc == 0, "rc": rc, "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue()}


class _DaemonHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        srv: WarmDaemonServer = self.server  # type: ignore[assignment]
        hdr = (self.headers.get("Authorization") or "").strip()
        if not hdr.startswith("Bearer "):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False
        got = hdr[7:].strip()
        if not hmac.compare_digest(got, srv.token):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        srv: WarmDaemonServer = self.server  # type: ignore[assignment]
        if self.path == "/health":
            srv.touch()
            self._send_json(
                200,
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "port": srv.server_address[1],
                    "version": __version__,
                    "uptime_sec": round(time.monotonic() - srv.started_at, 2),
                    "requests": srv.request_count,
                    "idle_sec": srv.idle_sec,
                },
            )
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        srv: WarmDaemonServer = self.server  # type: ignore[assignment]
        if self.path == "/shutdown":
            srv.begin_shutdown()
            self._send_json(200, {"ok": True, "stopping": True})
            threading.Thread(target=srv.shutdown, daemon=True).start()
            return
        if self.path != "/run":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if not srv.try_admit_request():
            self._send_json(503, {"ok": False, "error": "daemon_shutting_down"})
            return
        try:
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return
            if clen <= 0 or clen > _MAX_BODY_BYTES:
                self._send_json(413 if clen > _MAX_BODY_BYTES else 400, {"ok": False, "error": "invalid_body_size"})
                return
            try:
                body = json.loads(self.rfile.read(clen).decode("utf-8"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_json"})
                return
            argv = body.get("argv") if isinstance(body, dict) else None
            cwd = body.get("cwd") if isinstance(body, dict) else None
            if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                self._send_json(400, {"ok": False, "error": "argv must be list[str]"})
                return
            res = srv.execute_cli(argv, cwd=str(cwd) if isinstance(cwd, str) and cwd else None)
            self._send_json(200, res)
        finally:
            srv.touch(delta_flight=-1)


def serve_daemon(*, port: int = 0, idle_sec: float = 120.0, state_file: Path | None = None) -> int:
    """Run the warm loopback daemon until `/shutdown` or `idle_sec` inactivity auto-exit, draining admitted work before exit."""
    sfile = (state_file or default_state_file()).expanduser().resolve()
    token = secrets.token_hex(24)
    register_runtime_secret(token)
    srv = WarmDaemonServer(port, token=token, idle_sec=idle_sec, state_file=sfile)
    orig_out, orig_err = sys.stdout, sys.stderr
    srv._out_proxy = _ThreadLocalStream(orig_out)
    srv._err_proxy = _ThreadLocalStream(orig_err)
    sys.stdout = srv._out_proxy  # type: ignore[assignment]
    sys.stderr = srv._err_proxy  # type: ignore[assignment]

    bound_port = int(srv.server_address[1])
    _write_state_atomic(
        sfile,
        {
            "pid": os.getpid(),
            "port": bound_port,
            "token": token,
            "version": __version__,
            "protocol_version": DAEMON_PROTOCOL_VERSION,
            "idle_sec": srv.idle_sec,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    stop_ev = threading.Event()

    def _watchdog() -> None:
        step = min(1.0, max(0.05, srv.idle_sec / 4.0))
        while not stop_ev.wait(step):
            if srv.is_idle_expired():
                srv.shutdown()
                return

    threading.Thread(target=_watchdog, daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        srv.begin_shutdown()
    finally:
        stop_ev.set()
        srv.begin_shutdown()
        drain_deadline = time.monotonic() + 30.0
        while srv.in_flight_count() > 0 and time.monotonic() < drain_deadline:
            time.sleep(0.05)
        srv.server_close()
        sys.stdout = orig_out
        sys.stderr = orig_err
        cur = _read_state(sfile)
        if cur and cur.get("pid") == os.getpid():
            with contextlib.suppress(OSError):
                sfile.unlink()
    return 0


def daemon_status(*, state_file: Path | None = None) -> dict[str, Any]:
    """Check whether the warm daemon is alive (never returns token; never deletes state of a live PID)."""
    _reap_spawned()
    sfile = (state_file or default_state_file()).expanduser().resolve()
    st = _read_state(sfile)
    if not st:
        return {"ok": True, "running": False, "state_file": str(sfile)}
    port = int(st.get("port") or 0)
    token = str(st.get("token") or "")
    pid = int(st.get("pid") or 0)
    if port <= 0 or not token:
        return {"ok": True, "running": False, "state_file": str(sfile), "stale": True}
    try:
        health = _http_call(port, token, "GET", "/health", timeout=1.5)
        return {"ok": True, "running": True, "state_file": str(sfile), **health}
    except Exception:
        if pid > 0 and _pid_alive(pid):
            return {"ok": True, "running": True, "busy": True, "pid": pid, "port": port, "state_file": str(sfile)}
        cur = _read_state(sfile)
        if cur and cur.get("pid") == pid:
            with contextlib.suppress(OSError):
                sfile.unlink()
        return {"ok": True, "running": False, "state_file": str(sfile), "cleaned_stale": True}


def start_daemon_bg(*, idle_sec: float = 120.0, port: int = 0, timeout: float = 10.0, state_file: Path | None = None) -> dict[str, Any]:
    """Start the warm loopback daemon in a detached background process (cross-process idempotent under startup lock)."""
    _reap_spawned()
    sfile = (state_file or default_state_file()).expanduser().resolve()
    with file_lock(sfile.with_suffix(".start.lock"), timeout=max(5.0, float(timeout))):
        cur = daemon_status(state_file=sfile)
        if cur.get("running"):
            return {**cur, "already_running": True}

        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{SRC_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(SRC_ROOT)
        cmd = [sys.executable, "-m", "wsc.surfaces.cli", "daemon", "serve", "--idle-sec", str(idle_sec), "--port", str(port), "--state-file", str(sfile)]

        popen_kw: dict[str, Any] = {
            "cwd": str(SRC_ROOT),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kw["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        else:
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kw)
        with _SPAWNED_LOCK:
            _SPAWNED_DAEMONS.append(proc)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = daemon_status(state_file=sfile)
            if st.get("running") and not st.get("busy"):
                return {**st, "started": True}
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        return {"ok": False, "running": False, "error": "daemon_start_timeout", "state_file": str(sfile)}


def stop_daemon(*, state_file: Path | None = None) -> dict[str, Any]:
    """Gracefully stop a running warm loopback daemon via authenticated `POST /shutdown`."""
    _reap_spawned()
    sfile = (state_file or default_state_file()).expanduser().resolve()
    st = _read_state(sfile)
    if not st:
        return {"ok": True, "stopped": False, "was_running": False}
    port = int(st.get("port") or 0)
    token = str(st.get("token") or "")
    pid = int(st.get("pid") or 0)
    try:
        if port > 0 and token:
            _http_call(port, token, "POST", "/shutdown", timeout=2.0)
        same_proc = pid == os.getpid()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (sfile.is_file() or (not same_proc and pid > 0 and _pid_alive(pid))):
            time.sleep(0.05)
        still_alive = (not same_proc) and pid > 0 and _pid_alive(pid)
        if not still_alive:
            cur = _read_state(sfile)
            if cur and cur.get("pid") == pid:
                with contextlib.suppress(OSError):
                    sfile.unlink()
        return {"ok": True, "stopped": (not still_alive) and (not sfile.is_file()), "was_running": True}
    except Exception:
        if pid > 0 and _pid_alive(pid):
            return {"ok": False, "stopped": False, "was_running": True, "error": "shutdown_request_failed"}
        cur = _read_state(sfile)
        if cur and cur.get("pid") == pid:
            with contextlib.suppress(OSError):
                sfile.unlink()
        return {"ok": True, "stopped": False, "was_running": False, "cleaned_stale": True}
