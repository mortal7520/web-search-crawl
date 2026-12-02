#!/usr/bin/env python3
"""Wrapper for @jackwener/opencli that auto-launches Chrome on demand when needed."""

from __future__ import annotations

import csv
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import STATE_DIR, ensure_utf8_stdio, find_chrome, find_node, find_opencli_js  # noqa: E402
from core.locking import file_lock  # noqa: E402

_DAEMON_STATUS_URL = "http://127.0.0.1:19825/status"
_GRACEFUL_WAIT_S = 8.0
_RETRY_GRACEFUL_WAIT_S = 3.0
_FORCE_WAIT_S = 2.0
_NON_BROWSER_BUILTINS = frozenset({
    "list",
    "skills",
    "doctor",
    "completion",
    "convention-audit",
    "plugin",
    "adapter",
    "profile",
    "daemon",
    "help",
})
_BROWSER_BUILTINS = frozenset({"browser", "auth"})
_VALUE_FLAGS = frozenset({"--profile", "-f", "--format", "--trace", "--window", "--site-session", "--keep-tab"})
_MANIFEST_CACHE: dict[str, tuple[dict[tuple[str, str], bool], set[str]]] = {}


def _load_manifest(manifest_path: Path | None) -> tuple[dict[tuple[str, str], bool], set[str]]:
    """Load and cache `(site, name) -> browser_required` mappings from cli-manifest.json."""
    if manifest_path is None:
        return {}, set()
    key = str(manifest_path.resolve())
    if key in _MANIFEST_CACHE:
        return _MANIFEST_CACHE[key]
    mapping: dict[tuple[str, str], bool] = {}
    known_sites: set[str] = set()
    try:
        items = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                site = str(entry.get("site") or "").strip()
                name = str(entry.get("name") or "").strip()
                if site and name:
                    mapping[(site, name)] = bool(entry.get("browser"))
                    known_sites.add(site)
    except (OSError, ValueError):
        pass
    _MANIFEST_CACHE[key] = (mapping, known_sites)
    return mapping, known_sites


def _extract_command_pair(args: list[str]) -> tuple[str | None, str | None]:
    """Extract leading `(cmd0, cmd1)` positional tokens, skipping known option-value pairs."""
    positionals: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in _VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        positionals.append(tok)
        if len(positionals) >= 2:
            break
        idx += 1
    cmd0 = positionals[0] if len(positionals) >= 1 else None
    cmd1 = positionals[1] if len(positionals) >= 2 else None
    return cmd0, cmd1


def command_needs_browser(args: list[str], manifest_path: Path | None) -> bool:
    """Return True only if the given OpenCLI CLI arguments require a browser extension."""
    if not args or any(a in ("-h", "--help", "-V", "--version") for a in args):
        return False
    cmd0, cmd1 = _extract_command_pair(args)
    if not cmd0:
        return False
    if cmd0 in _NON_BROWSER_BUILTINS:
        return False
    if cmd0 in _BROWSER_BUILTINS:
        return True
    if not cmd1:
        return False
    mapping, known_sites = _load_manifest(manifest_path)
    if (cmd0, cmd1) in mapping:
        return mapping[(cmd0, cmd1)]
    if cmd0 in known_sites:
        return False
    return (Path.home() / ".opencli" / "clis" / cmd0).exists()


def _daemon_status(timeout: float = 1.5) -> dict[str, Any] | None:
    """Query the local OpenCLI daemon status endpoint, bypassing ambient HTTP proxies."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(_DAEMON_STATUS_URL, headers={"X-OpenCLI": "1"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _ensure_daemon(node_exe: str, opencli_js: str) -> dict[str, Any] | None:
    """Ensure the OpenCLI daemon is running and return its status dictionary if reachable."""
    status = _daemon_status()
    if status is not None:
        return status
    daemon_js = Path(opencli_js).resolve().parent / "daemon.js"
    if not daemon_js.is_file():
        return None
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        subprocess.Popen(
            [node_exe, str(daemon_js)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError:
        return None
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        time.sleep(0.25)
        status = _daemon_status()
        if status is not None:
            return status
    return None


def _current_desktop_name() -> str:
    """Return the current Windows thread desktop name (e.g. 'Default' or 'exebox-...')."""
    if os.name != "nt":
        return ""
    try:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        k32.GetCurrentThreadId.restype = wintypes.DWORD
        u32.GetThreadDesktop.argtypes = [wintypes.DWORD]
        u32.GetThreadDesktop.restype = wintypes.HANDLE
        u32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        u32.GetUserObjectInformationW.restype = wintypes.BOOL
        desk = u32.GetThreadDesktop(k32.GetCurrentThreadId())
        if not desk:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD(0)
        ok = u32.GetUserObjectInformationW(desk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))
        return buf.value if ok else ""
    except Exception:
        return ""


def _process_image_path(pid: int) -> str | None:
    """Return full executable path for a Windows PID via QueryFullProcessImageNameW."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return None
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _chrome_pids(chrome_exe: str | None = None) -> set[int]:
    """Return running Chrome PIDs matching the exact resolved target Chrome binary."""
    if os.name != "nt":
        return set()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return set()

    candidates: set[int] = set()
    for row in csv.reader(io.StringIO(proc.stdout or "")):
        if len(row) >= 2 and row[0].strip().lower() == "chrome.exe":
            try:
                candidates.add(int(row[1].strip()))
            except ValueError:
                pass
    if not candidates:
        return set()

    target_exe = chrome_exe if chrome_exe is not None else find_chrome()
    if not target_exe:
        return set() if chrome_exe is not None else candidates
    try:
        target_norm = os.path.normcase(str(Path(target_exe).resolve()))
    except OSError:
        target_norm = os.path.normcase(str(target_exe))

    matched: set[int] = set()
    for pid in candidates:
        img = _process_image_path(pid)
        if not img:
            continue
        try:
            img_norm = os.path.normcase(str(Path(img).resolve()))
        except OSError:
            img_norm = os.path.normcase(img)
        if img_norm == target_norm:
            matched.add(pid)
    return matched


def _run_taskkill(args: list[str]) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.run(
            ["taskkill", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _wait_new_chrome_empty(timeout_s: float, pids_before: set[int], chrome_exe: str | None) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not (_chrome_pids(chrome_exe) - pids_before):
            return True
        time.sleep(0.3)
    return not (_chrome_pids(chrome_exe) - pids_before)


def _graceful_close_chrome(
    spawned_pid: int,
    pids_before: set[int],
    chrome_exe: str | None = None,
) -> None:
    """Close auto-launched Chrome PIDs gracefully, refusing to touch pre-existing Chrome."""
    if pids_before or os.name != "nt":
        return
    _run_taskkill(["/PID", str(spawned_pid)])
    if _wait_new_chrome_empty(_GRACEFUL_WAIT_S, pids_before, chrome_exe):
        return
    remaining = sorted(_chrome_pids(chrome_exe) - pids_before)
    if remaining:
        for pid in remaining:
            _run_taskkill(["/PID", str(pid)])
        if _wait_new_chrome_empty(_RETRY_GRACEFUL_WAIT_S, pids_before, chrome_exe):
            return
    remaining = sorted(_chrome_pids(chrome_exe) - pids_before)
    if remaining:
        for pid in remaining:
            _run_taskkill(["/F", "/T", "/PID", str(pid)])
        _wait_new_chrome_empty(_FORCE_WAIT_S, pids_before, chrome_exe)


def _poll_extension_connected(timeout_s: float, step_s: float = 0.4) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st = _daemon_status()
        if st and st.get("extensionConnected") is True:
            return True
        time.sleep(step_s)
    st = _daemon_status()
    return bool(st and st.get("extensionConnected") is True)


def ensure_browser_ready(
    node_exe: str,
    opencli_js: str,
    *,
    is_default_desktop: bool,
) -> tuple[bool, int | None, set[int]]:
    """Ensure the OpenCLI browser extension is connected, launching Chrome if closed."""
    status = _ensure_daemon(node_exe, opencli_js)
    if status and status.get("extensionConnected") is True:
        return False, None, set()

    chrome_exe = find_chrome()
    pids_before = _chrome_pids(chrome_exe)
    if pids_before:
        _poll_extension_connected(5.0)
        return False, None, pids_before

    if not chrome_exe:
        print(
            "[opencli-wrapper] warning: Chrome executable not found; skipping auto-launch.",
            file=sys.stderr,
        )
        return False, None, pids_before

    profile = os.environ.get("WSC_OPENCLI_CHROME_PROFILE", "Default").strip() or "Default"
    try:
        launch_timeout = float(os.environ.get("WSC_OPENCLI_LAUNCH_TIMEOUT", "25.0"))
    except ValueError:
        launch_timeout = 25.0
    launch_timeout = max(5.0, min(90.0, launch_timeout))

    chrome_cmd = [
        chrome_exe,
        f"--profile-directory={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
    ]
    flags = 0
    startupinfo = None
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 7 if is_default_desktop else 1

    print(
        f"[opencli-wrapper] launching Chrome (profile={profile}) for OpenCLI extension bridge...",
        file=sys.stderr,
    )
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            chrome_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            startupinfo=startupinfo,
        )
    except OSError as exc:
        print(f"[opencli-wrapper] warning: failed to launch Chrome: {exc}", file=sys.stderr)
        return False, None, pids_before

    if _poll_extension_connected(launch_timeout):
        elapsed = time.monotonic() - t0
        print(
            f"[opencli-wrapper] OpenCLI extension connected in {elapsed:.1f}s.",
            file=sys.stderr,
        )
    else:
        print(
            f"[opencli-wrapper] warning: OpenCLI extension did not connect within {launch_timeout:.0f}s.",
            file=sys.stderr,
        )
    return True, proc.pid, pids_before


def _run_node_opencli(node_exe: str, opencli_js: str, args: list[str]) -> int:
    return int(subprocess.run([node_exe, opencli_js, *args]).returncode)


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    args = sys.argv[1:] if argv is None else list(argv)

    node_exe = find_node()
    opencli_js = find_opencli_js()
    if not node_exe or not opencli_js:
        print(
            "[opencli-wrapper] error: node or @jackwener/opencli entry point not found.",
            file=sys.stderr,
        )
        return 1

    auto_launch = os.environ.get("WSC_OPENCLI_AUTO_LAUNCH", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    manifest_path = Path(opencli_js).resolve().parents[2] / "cli-manifest.json"
    needs = auto_launch and command_needs_browser(args, manifest_path)
    if not needs:
        return _run_node_opencli(node_exe, opencli_js, args)

    is_default = _current_desktop_name().lower() == "default"
    close_mode = os.environ.get("WSC_OPENCLI_CLOSE_BROWSER", "auto").strip().lower()
    should_close = (close_mode == "always") or (close_mode == "auto" and not is_default)

    chrome_exe = find_chrome()
    lock_path = STATE_DIR / "opencli-launch.lock"
    if should_close:
        with file_lock(lock_path, timeout=60.0):
            launched, spawned_pid, pids_before = ensure_browser_ready(
                node_exe, opencli_js, is_default_desktop=is_default
            )
            try:
                return _run_node_opencli(node_exe, opencli_js, args)
            finally:
                if launched and spawned_pid:
                    _graceful_close_chrome(spawned_pid, pids_before, chrome_exe)

    with file_lock(lock_path, timeout=60.0):
        ensure_browser_ready(node_exe, opencli_js, is_default_desktop=is_default)
    return _run_node_opencli(node_exe, opencli_js, args)


if __name__ == "__main__":
    raise SystemExit(main())
