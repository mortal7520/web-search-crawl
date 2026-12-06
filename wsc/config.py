"""Declarative paths, cached module switchboard (`modules.toml` + `local/overlay.toml`), file lock, and Windows-safe process-tree subprocess runner."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

SRC_ROOT = Path(__file__).resolve().parent.parent
APP_ROOT = Path(os.environ.get("WSC_APP_ROOT") or r"D:\Apps\WebSearchCrawl")
BIN_DIR = APP_ROOT / "bin"
VENV_DIR = APP_ROOT / "venv"
STATE_DIR = APP_ROOT / "state"
MODELS_DIR = Path(os.environ.get("WSC_MODELS_DIR") or (APP_ROOT / "models"))
MEMORY_DIR = Path(os.environ.get("WSC_MEMORY_DIR") or (APP_ROOT / "memory_lancedb"))
STATUS_DIR = APP_ROOT / "status"
OUT_DIR = APP_ROOT / "out"
OVERLAY_PATH = APP_ROOT / "local" / "overlay.toml"

# Populate default runtime paths so Crawl4AI, Scrapling, mcporter, and PinchTab work identically from Python, CLI, or MCP.
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(APP_ROOT / "browsers" / "playwright"))
os.environ.setdefault("MCPORTER_CONFIG", str(APP_ROOT / "config" / "mcporter.json"))
os.environ.setdefault("PINCHTAB_CONFIG", str(APP_ROOT / "config" / "pinchtab.json"))
os.environ.setdefault("CLOAKBROWSER_CACHE_DIR", str(APP_ROOT / "browsers" / "cloakbrowser"))
os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")

_ENV_DETACH_MAP = {
    "browser_ego": ("EGO_LITE_DISABLED",),
    "browser_cf": ("WSC_CF_OFFLOAD_DISABLED",),
    "desktop_cua": ("CUA_DRIVER_DISABLED",),
    "gpu_vulkan": ("WSC_GPU_DISABLED",),
}
_MOD_CACHE_LOCK = threading.Lock()
_MOD_CACHE: tuple[tuple[Any, ...], dict[str, dict[str, Any]]] | None = None


def ensure_utf8_stdio() -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def find_bin(*names: str, extra: tuple[Path, ...] = ()) -> str | None:
    for p in extra:
        if p.is_file():
            return str(p)
    py_scripts = Path(sys.executable).resolve().parent
    for name in names:
        for base in (BIN_DIR, BIN_DIR / "obscura", BIN_DIR / "llama", py_scripts):
            cand = base / name
            if cand.is_file():
                return str(cand)
        if hit := shutil.which(name):
            return hit
    return None


def find_node() -> Path | None:
    hit = find_bin("node.exe", "node", extra=(Path(r"C:\Program Files\nodejs\node.exe"),))
    return Path(hit) if hit else None


def find_chrome() -> Path | None:
    hit = find_bin(
        "chrome.exe",
        "chrome",
        extra=(
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe",
        ),
    )
    return Path(hit) if hit else None


def find_opencli_js() -> Path | None:
    base = APP_ROOT / "node-tools" / "node_modules" / "@jackwener" / "opencli"
    for cand in (base / "dist" / "src" / "main.js", base / "dist" / "main.js", base / "dist" / "cli.js"):
        if cand.is_file():
            return cand
    return None


@contextlib.contextmanager
def file_lock(lock_path: str | Path, *, timeout: float = 15.0):
    """Cross-platform advisory file lock for shared host browser launch coordination."""
    lp = Path(lock_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fh = lp.open("a+b")
    deadline = time.monotonic() + max(0.5, float(timeout))
    locked = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out acquiring lock {lp}")
                time.sleep(0.05)
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            fh.close()


def _mtime_sig(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return -1


def load_modules(
    modules_toml: Path | None = None,
    overlay_toml: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load declarative `modules.toml` merged with `local/overlay.toml` and env toggles (cached by mtime + env)."""
    global _MOD_CACHE
    spec_path = modules_toml or (SRC_ROOT / "modules.toml")
    ov_path = overlay_toml or OVERLAY_PATH
    env_sig = (
        os.environ.get("WSC_DISABLE_MODULES", ""),
        os.environ.get("WSC_DISABLE_CAPSULES", ""),
        os.environ.get("WSC_ENABLE_MODULES", ""),
        os.environ.get("WSC_ENABLE_CAPSULES", ""),
        os.environ.get("EGO_LITE_DISABLED", ""),
        os.environ.get("WSC_CF_OFFLOAD_DISABLED", ""),
        os.environ.get("CUA_DRIVER_DISABLED", ""),
        os.environ.get("WSC_GPU_DISABLED", ""),
    )
    ckey = (str(spec_path), _mtime_sig(spec_path), str(ov_path), _mtime_sig(ov_path), env_sig)
    with _MOD_CACHE_LOCK:
        if _MOD_CACHE is not None and _MOD_CACHE[0] == ckey:
            return {k: dict(v) for k, v in _MOD_CACHE[1].items()}

    data = tomllib.loads(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else {}
    raw_mods = dict(data.get("modules") or {})
    ov_overrides: dict[str, Any] = {}
    if ov_path.is_file():
        with contextlib.suppress(Exception):
            ov_data = tomllib.loads(ov_path.read_text(encoding="utf-8"))
            ov_overrides = dict(ov_data.get("modules_override") or ov_data.get("capsules_override") or {})

    alias_map = {
        "ego_lite": "browser_ego",
        "cf_browser_run": "browser_cf",
        "cua_vision_bridge": "desktop_cua",
        "tailnet_offload": "desktop_cua",
    }
    for k, v in list(ov_overrides.items()):
        if k in alias_map and alias_map[k] not in ov_overrides:
            ov_overrides[alias_map[k]] = v

    dis_env = {x.strip().lower() for x in (env_sig[0] + "," + env_sig[1]).split(",") if x.strip()}
    en_env = {x.strip().lower() for x in (env_sig[2] + "," + env_sig[3]).split(",") if x.strip()}

    out: dict[str, dict[str, Any]] = {}
    for mid, meta in raw_mods.items():
        cfg = dict(meta)
        enabled = bool(cfg.get("enabled", True))
        if mid in ov_overrides:
            enabled = bool(ov_overrides[mid])
        if mid.lower() in en_env:
            enabled = True
        if mid.lower() in dis_env:
            enabled = False
        for env_k in _ENV_DETACH_MAP.get(mid, ()):
            if os.environ.get(env_k, "").strip().lower() in {"1", "true", "yes"}:
                enabled = False
        cfg["id"] = mid
        cfg["enabled"] = enabled
        cfg["state"] = "ACTIVE" if enabled else "DETACHED"
        out[mid] = cfg

    with _MOD_CACHE_LOCK:
        _MOD_CACHE = (ckey, {k: dict(v) for k, v in out.items()})
    return out


def is_module_enabled(module_id: str) -> bool:
    info = load_modules().get(module_id)
    return bool(info and info.get("enabled"))


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=3.0)


def run_cmd(
    cmd: list[str],
    *,
    timeout: float = 45.0,
    max_stdout: int = 8 * 1024 * 1024,
    stdin_bytes: bytes | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run subprocess with hard timeout, output byte caps, and Windows process-tree cleanup."""
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env,
        creationflags=creationflags,
    )
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(pipe: Any, dst: list[bytes], cap: int) -> None:
        total = 0
        try:
            while chunk := pipe.read(65536):
                if total < cap:
                    dst.append(chunk[: cap - total])
                    total += len(chunk)
        finally:
            with contextlib.suppress(OSError):
                pipe.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, max_stdout), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, 256 * 1024), daemon=True)
    t_out.start()
    t_err.start()
    try:
        if stdin_bytes is not None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.write(stdin_bytes)
                proc.stdin.close()
        proc.wait(timeout=max(1.0, float(timeout)))
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        raise TimeoutError(f"command timed out after {timeout:.1f}s: {cmd[0]}")
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    return int(proc.returncode or 0), b"".join(out_chunks), b"".join(err_chunks)
