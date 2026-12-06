"""Daemon state file management, localhost Origin validation, and lazy client IPC."""

from __future__ import annotations

import atexit
import contextlib
import hmac
import http.client
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from core.env import SRC_ROOT, STATE_DIR, VENV_DIR

DEFAULT_STATE_FILE = STATE_DIR / "daemon.json"
DEFAULT_IDLE_SEC = 900.0
_IPC_LOCK = threading.Lock()
_STATE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_KEEPALIVE_CONNS: dict[int, http.client.HTTPConnection] = {}


def _close_ipc_conns() -> None:
    with _IPC_LOCK:
        for conn in _KEEPALIVE_CONNS.values():
            with contextlib.suppress(Exception):
                conn.close()
        _KEEPALIVE_CONNS.clear()


atexit.register(_close_ipc_conns)

_ALLOWED_ORIGINS = frozenset({
    "http://127.0.0.1",
    "http://localhost",
    "https://127.0.0.1",
    "https://localhost",
    "http://[::1]",
    "https://[::1]",
})


def daemon_state_path(state_file: str | Path | None = None) -> Path:
    if state_file is not None:
        return Path(state_file)
    env_p = os.environ.get("WSC_DAEMON_STATE")
    if env_p:
        return Path(env_p)
    return DEFAULT_STATE_FILE


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def is_allowed_origin(origin: str | None) -> bool:
    """Return True when Origin is absent (native CLI/non-browser) or strictly loopback."""
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlsplit(origin.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    base = f"{parsed.scheme}://{f'[{host}]' if ':' in host else host}"
    return base in _ALLOWED_ORIGINS


def verify_bearer(auth_header: str | None, expected_token: str) -> bool:
    if not auth_header or not expected_token:
        return False
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected_token)


def read_state(state_file: str | Path | None = None) -> dict[str, Any] | None:
    p = daemon_state_path(state_file)
    try:
        st = p.stat()
    except OSError:
        _STATE_CACHE.pop(str(p), None)
        return None
    key = str(p)
    cached = _STATE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            _STATE_CACHE[key] = (st.st_mtime_ns, data)
            return data
    except (OSError, ValueError):
        return None
    return None


def write_state(info: dict[str, Any], state_file: str | Path | None = None) -> Path:
    p = daemon_state_path(state_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(info, indent=2), encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(p)
    _STATE_CACHE.pop(str(p), None)
    return p


def remove_state(state_file: str | Path | None = None, expected_pid: int | None = None) -> None:
    p = daemon_state_path(state_file)
    if not p.is_file():
        return
    if expected_pid is not None:
        cur = read_state(p)
        if cur and int(cur.get("pid") or 0) != int(expected_pid):
            return
    _STATE_CACHE.pop(str(p), None)
    with contextlib.suppress(OSError):
        p.unlink()


def daemon_request(
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    state_file: str | Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    info = read_state(state_file)
    if not info:
        raise RuntimeError("daemon_not_running")
    port = int(info["port"])
    headers = {"Authorization": f"Bearer {info['token']}", "Connection": "keep-alive"}
    body: bytes | None = None
    method = "GET"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    with _IPC_LOCK:
        for attempt in range(2):
            conn = _KEEPALIVE_CONNS.get(port)
            if conn is None:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
                _KEEPALIVE_CONNS[port] = conn
            else:
                conn.timeout = timeout
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status >= 400:
                    raise urllib.error.HTTPError(
                        f"http://127.0.0.1:{port}{path}", resp.status, resp.reason, resp.headers, None,
                    )
                if resp.will_close:
                    _KEEPALIVE_CONNS.pop(port, None)
                    with contextlib.suppress(Exception):
                        conn.close()
                return json.loads(raw.decode("utf-8"))
            except (http.client.HTTPException, OSError):
                _KEEPALIVE_CONNS.pop(port, None)
                with contextlib.suppress(Exception):
                    conn.close()
                if attempt == 1:
                    raise
    raise RuntimeError("daemon_request_failed")


def ensure_daemon_running(
    *,
    state_file: str | Path | None = None,
    idle_timeout_sec: float | None = None,
    startup_timeout: float = 8.0,
) -> dict[str, Any]:
    """Return healthy daemon info, lazily spawning a background daemon if needed."""
    p = daemon_state_path(state_file)
    info = read_state(p)
    if info:
        with contextlib.suppress(OSError, urllib.error.URLError, ValueError, RuntimeError):
            h = daemon_request("/v1/health", state_file=p, timeout=1.5)
            if h.get("ok"):
                return info

    py_exe = VENV_DIR / "Scripts" / "python.exe"
    if not py_exe.is_file():
        py_exe = Path(sys.executable)
    idle = idle_timeout_sec if idle_timeout_sec is not None else float(os.environ.get("WSC_DAEMON_IDLE_SEC", DEFAULT_IDLE_SEC))
    cmd = [
        str(py_exe),
        str(SRC_ROOT / "daemon" / "server.py"),
        "--state-file",
        str(p),
        "--idle-sec",
        str(idle),
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        info = read_state(p)
        if info:
            with contextlib.suppress(OSError, urllib.error.URLError, ValueError, RuntimeError):
                h = daemon_request("/v1/health", state_file=p, timeout=1.0)
                if h.get("ok"):
                    return info
        time.sleep(0.08)
    raise RuntimeError("Failed to start WebSearchCrawl warm daemon within timeout")
