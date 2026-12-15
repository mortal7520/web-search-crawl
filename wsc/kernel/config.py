"""L0 runtime paths (Windows/WSL/Linux portable), binary discovery, file lock, Windows Job Object, bounded subprocess, and secret-safe env."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import ctypes
import os
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import threading
import time
from pathlib import Path
from typing import Any, Callable


def _default_app_root() -> Path:
    if env := os.environ.get("WSC_APP_ROOT", "").strip():
        return Path(env)
    if os.name == "nt":
        d_apps = Path(r"D:\Apps\WebSearchCrawl")
        if d_apps.parent.exists() or Path("D:\\").exists():
            return d_apps
        local_app = os.environ.get("LOCALAPPDATA")
        return (Path(local_app) / "WebSearchCrawl") if local_app else (Path.home() / ".web-search-crawl")
    wsl_d = Path("/mnt/d/Apps/WebSearchCrawl")
    if wsl_d.exists():
        return wsl_d
    return Path.home() / ".local" / "share" / "web-search-crawl"


SRC_ROOT = Path(__file__).resolve().parent.parent.parent
APP_ROOT = _default_app_root()
BIN_DIR = APP_ROOT / "bin"
VENV_DIR = APP_ROOT / "venv"
STATE_DIR = APP_ROOT / "state"
CONFIG_DIR = APP_ROOT / "config"
CACHE_DIR = APP_ROOT / "cache"
MODELS_DIR = Path(os.environ.get("WSC_MODELS_DIR") or (APP_ROOT / "models"))
MEMORY_DIR = Path(os.environ.get("WSC_MEMORY_DIR") or (APP_ROOT / "memory_lancedb"))
ARCHIVE_DIR = Path(os.environ.get("WSC_ARCHIVE_DIR") or (APP_ROOT / "archive"))
STATUS_DIR = APP_ROOT / "status"
OUT_DIR = APP_ROOT / "out"
OVERLAY_PATH = APP_ROOT / "local" / "overlay.toml"
FLASHRANK_CACHE_DIR = CACHE_DIR / "flashrank"
CRAWL4AI_CACHE_DIR = CACHE_DIR / "crawl4ai"

# Keep third-party browser & crawler caches off C: drive and consistent across CLI/MCP/Python.
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(APP_ROOT / "browsers" / "playwright"))
os.environ.setdefault("MCPORTER_CONFIG", str(CONFIG_DIR / "mcporter.json"))
os.environ.setdefault("PINCHTAB_CONFIG", str(CONFIG_DIR / "pinchtab.json"))
os.environ.setdefault("CLOAKBROWSER_CACHE_DIR", str(APP_ROOT / "browsers" / "cloakbrowser"))
os.environ.setdefault("CRAWL4_AI_BASE_DIRECTORY", str(CRAWL4AI_CACHE_DIR))
os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")

_ENV_CACHE_LOCK = threading.Lock()
_ENV_CACHE: tuple[int, dict[str, str]] | None = None
_SECRET_HOOKS: list[Callable[[str], None]] = []
_JOB_HANDLE: int | None = None
_JOB_LOCK = threading.Lock()


def register_secret_redactor(hook: Callable[[str], None]) -> None:
    if hook not in _SECRET_HOOKS:
        _SECRET_HOOKS.append(hook)


def ensure_utf8_stdio() -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


def safe_is_file(candidate: str | Path | None) -> bool:
    """Windows-safe Path.is_file() that never raises WinError 123 on inline text strings."""
    if not candidate:
        return False
    s = str(candidate)
    if len(s) > 400 or "\n" in s or "\r" in s:
        return False
    try:
        return Path(s).is_file()
    except OSError:
        return False


def run_async(coro: Any) -> Any:
    """Safely run an async coroutine whether or not an event loop is already active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def sqlite_journal_mode(db_path: str | Path) -> str:
    """Use DELETE journal mode on WSL DrvFS `/mnt/*` (9p lacks WAL shm/mmap safety); WAL elsewhere."""
    if os.name != "nt":
        raw = str(db_path).replace("\\", "/")
        if raw.startswith("/mnt/"):
            return "DELETE"
    return "WAL"


def native_sqlite_dir(preferred: Path | None = None) -> Path:
    """Return a WAL-safe directory for third-party SQLite stores (`hishel`, `scrapling`) that hardcode WAL mode."""
    base = preferred or STATE_DIR
    if os.name != "nt" and str(base).replace("\\", "/").startswith("/mnt/"):
        xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
        root = Path(xdg) if xdg else (Path.home() / ".cache")
        return root / "web-search-crawl" / "state"
    return base


_CHARSET_RE = re.compile(r"""(?:^|;)\s*charset\s*=\s*["']?([a-zA-Z0-9._-]+)""", re.I)


def decode_http_bytes(raw: bytes, content_type: str = "", *, meta: dict[str, Any] | None = None) -> str:
    """Decode HTTP and WARC bytes. Never commit to a lossy decode before trying the declarations."""
    from w3lib.encoding import html_body_declared_encoding, read_bom, resolve_encoding

    if not raw:
        return ""
    bom, prefix = read_bom(raw[:4])
    mime = (content_type or "").partition(";")[0].strip().lower()
    header = _CHARSET_RE.search(content_type or "")
    declared = resolve_encoding(header[1]) if header else None
    html = mime in {"", "text/html", "application/xhtml+xml"}
    label = html_body_declared_encoding(raw[:4096]) if html and not bom else None
    tag = resolve_encoding(label) if label else None
    candidates = [(bom, "bom")] if bom else [(declared, "http"), (tag, "meta")]
    data = raw[len(prefix):] if prefix else raw
    encoding, source = bom or declared or tag or "utf-8", "fallback"
    text = None
    issue = ""
    for codec, origin in candidates:
        if not codec or (text is not None and codec == encoding):
            continue
        try:
            decoded = data.decode(codec)
        except (LookupError, UnicodeDecodeError):
            continue
        if text is None:
            text, encoding, source = decoded, codec, origin
        elif text != decoded:
            issue = "conflicting_declarations"
    # Web GBK labels also cover GB18030 extensions. Prefer a valid explicit declaration.
    if text is None and not bom and "gbk" in (declared, tag):
        with contextlib.suppress(UnicodeDecodeError):
            text, encoding, source = data.decode("gb18030"), "gb18030", "gbk_compat"
    if not issue and encoding in {"gbk", "gb18030"} and text is not None and not data.isascii():
        # Some UTF-8 prose is also legal GBK. A single wrong label need not cause a decode error.
        with contextlib.suppress(UnicodeDecodeError):
            if data.decode("utf-8") != text:
                issue = "ambiguous_encoding"
    if text is None and not bom:
        with contextlib.suppress(UnicodeDecodeError):
            text, encoding = data.decode("utf-8"), "utf-8"
    if text is None:
        # Keep the declared encoding even when a discarded comment contains a bad byte.
        if encoding == "gbk":
            encoding = "gb18030"
        try:
            text = data.decode(encoding, errors="replace")
        except (LookupError, UnicodeError):
            encoding = "utf-8"
            text = data.decode(encoding, errors="replace")
        issue = "invalid_bytes"
    if meta is not None:
        meta.update(encoding=encoding, encoding_source=source)
        if issue:
            meta["decode_issue"] = issue
    return text


def find_bin(*names: str, extra: tuple[Path, ...] = ()) -> str | None:
    for p in extra:
        if safe_is_file(p):
            return str(p)
    py_dir = Path(sys.executable).parent
    scripts_dir = Path(sysconfig.get_path("scripts") or str(py_dir))
    venv_scripts = VENV_DIR / ("Scripts" if os.name == "nt" else "bin")
    bases: list[Path] = [BIN_DIR, BIN_DIR / "obscura", BIN_DIR / "llama", py_dir, scripts_dir, venv_scripts]
    seen_bases: set[str] = set()
    uniq_bases: list[Path] = []
    for b in bases:
        k = str(b)
        if k not in seen_bases:
            seen_bases.add(k)
            uniq_bases.append(b)
    for name in names:
        if os.name != "nt" and name.lower().endswith((".exe", ".cmd", ".bat")):
            continue
        for base in uniq_bases:
            cand = base / name
            if safe_is_file(cand):
                return str(cand)
        if hit := shutil.which(name):
            if os.name != "nt" and hit.lower().endswith((".exe", ".cmd", ".bat")):
                continue
            return hit
    return None


def find_node() -> Path | None:
    extras = (Path(r"C:\Program Files\nodejs\node.exe"),) if os.name == "nt" else ()
    hit = find_bin("node.exe", "node", extra=extras) if os.name == "nt" else find_bin("node")
    return Path(hit) if hit else None


def find_chrome() -> Path | None:
    if os.name == "nt":
        extras = (
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe",
        )
        hit = find_bin("chrome.exe", "chrome", extra=extras)
    else:
        hit = find_bin("google-chrome", "chromium", "chromium-browser", "chrome")
    return Path(hit) if hit else None


def find_opencli_js() -> Path | None:
    base = APP_ROOT / "node-tools" / "node_modules" / "@jackwener" / "opencli"
    for cand in (base / "dist" / "src" / "main.js", base / "dist" / "main.js", base / "dist" / "cli.js"):
        if safe_is_file(cand):
            return cand
    return None


def _load_dotenv_cached() -> dict[str, str]:
    global _ENV_CACHE
    env_file = CONFIG_DIR / ".env"
    try:
        mtime = env_file.stat().st_mtime_ns
    except OSError:
        return {}
    with _ENV_CACHE_LOCK:
        if _ENV_CACHE is not None and _ENV_CACHE[0] == mtime:
            return _ENV_CACHE[1]
    parsed: dict[str, str] = {}
    try:
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            if s.startswith("export "):
                s = s[7:].strip()
            k, v = s.split("=", 1)
            key = k.strip()
            val = v.strip()
            if val and val[0] in ("'", '"') and len(val) >= 2 and val[-1] == val[0]:
                val = val[1:-1]
            elif " #" in val:
                val = val.split(" #", 1)[0].strip()
            if key and val:
                parsed[key] = val
    except OSError:
        return {}
    with _ENV_CACHE_LOCK:
        _ENV_CACHE = (mtime, parsed)
    return parsed


def read_runtime_secret(key: str) -> str:
    """Read an API key from process env or `APP_ROOT/config/.env` in-memory only (auto-registers redaction)."""
    val = os.environ.get(key, "").strip() or _load_dotenv_cached().get(key, "")
    if val and len(val) >= 8:
        for hook in _SECRET_HOOKS:
            with contextlib.suppress(Exception):
                hook(val)
    return val


def attach_kill_on_close(proc: subprocess.Popen) -> bool:
    """Bind a child process to a Windows Job Object (`KILL_ON_JOB_CLOSE`) so crashes never leave zombie GPUs/browsers."""
    global _JOB_HANDLE
    if os.name != "nt" or proc.poll() is not None:
        return False
    try:
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        with _JOB_LOCK:
            if _JOB_HANDLE is None:
                k32.CreateJobObjectW.restype = wintypes.HANDLE
                k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
                hjob = k32.CreateJobObjectW(None, None)
                if not hjob:
                    return False

                class _IO_COUNTERS(ctypes.Structure):
                    _fields_ = [(f, ctypes.c_uint64) for f in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

                class _BASIC_LIMIT(ctypes.Structure):
                    _fields_ = [
                        ("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD),
                    ]

                class _EXT_LIMIT(ctypes.Structure):
                    _fields_ = [
                        ("BasicLimitInformation", _BASIC_LIMIT),
                        ("IoInfo", _IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t),
                    ]

                info = _EXT_LIMIT()
                info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
                k32.SetInformationJobObject.restype = wintypes.BOOL
                if not k32.SetInformationJobObject(hjob, 9, ctypes.byref(info), ctypes.sizeof(info)):
                    k32.CloseHandle(hjob)
                    return False
                _JOB_HANDLE = int(hjob)

            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            hproc = int(getattr(proc, "_handle", 0) or 0)
            if hproc:
                return bool(k32.AssignProcessToJobObject(wintypes.HANDLE(_JOB_HANDLE), wintypes.HANDLE(hproc)))
    except Exception:
        return False
    return False


@contextlib.contextmanager
def file_lock(lock_path: str | Path, *, timeout: float = 15.0):
    """Cross-platform advisory file lock (`msvcrt` on Windows, `fcntl` on POSIX/WSL)."""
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


def kill_process_tree(proc: subprocess.Popen, *, own_process_group: bool = False) -> None:
    """Terminate child process (and its isolated process group ONLY when child owns a separate PGID)."""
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
    else:
        with contextlib.suppress(OSError):
            pgid = os.getpgid(proc.pid)
            my_pgid = os.getpgrp()
            if pgid != my_pgid and (own_process_group or pgid == proc.pid):
                os.killpg(pgid, 9)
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
    cancel_event: threading.Event | None = None,
    allow_shell_shim: bool = False,
) -> tuple[int, bytes, bytes]:
    """Run subprocess with hard timeout (covering stdin write), BatBadBut `.cmd`/`.bat` defense, cancel_event, output caps, and isolated PGID cleanup."""
    if os.name == "nt" and not allow_shell_shim and cmd and str(cmd[0]).strip().lower().endswith((".cmd", ".bat")):
        raise ValueError(f"Refusing to execute Windows shell shim (.cmd/.bat): {cmd[0]}")
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    popen_kw: dict[str, Any] = {}
    if os.name != "nt":
        popen_kw["start_new_session"] = True
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env,
        creationflags=creationflags,
        **popen_kw,
    )
    deadline = time.monotonic() + max(0.05, float(timeout))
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

    def _feed_stdin(pipe: Any, data: bytes) -> None:
        try:
            view = memoryview(data)
            pos = 0
            while pos < len(view):
                written = pipe.write(view[pos : pos + 65536])
                if not written:
                    break
                pos += written
            pipe.flush()
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                pipe.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, max_stdout), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, 256 * 1024), daemon=True)
    t_out.start()
    t_err.start()
    t_in: threading.Thread | None = None
    if stdin_bytes is not None and proc.stdin is not None:
        t_in = threading.Thread(target=_feed_stdin, args=(proc.stdin, stdin_bytes), daemon=True)
        t_in.start()
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if cancel_event is not None and cancel_event.is_set():
                kill_process_tree(proc, own_process_group=True)
                raise TimeoutError(f"command cancelled: {cmd[0]}")
            step = min(rem, 0.2) if cancel_event is not None else rem
            try:
                proc.wait(timeout=step)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is None:
                    raise
    except subprocess.TimeoutExpired:
        kill_process_tree(proc, own_process_group=True)
        raise TimeoutError(f"command timed out after {timeout:.1f}s: {cmd[0]}")
    finally:
        if t_in is not None:
            t_in.join(timeout=1.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    return int(proc.returncode or 0), b"".join(out_chunks), b"".join(err_chunks)
