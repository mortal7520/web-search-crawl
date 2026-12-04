"""Advisory file locks shared by the crawler and standalone deployment scripts."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import threading
import time
from typing import Iterator

_HELD = threading.local()
_FORK_GUARD = threading.RLock()
_OWNER_HANDLES = set()


def _after_fork():
    # A forked child must not keep its parent's flock or helper stdin alive.
    for handle in _OWNER_HANDLES:
        handle.close()
    _OWNER_HANDLES.clear()
    _FORK_GUARD.release()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_FORK_GUARD.acquire, after_in_parent=_FORK_GUARD.release, after_in_child=_after_fork)


def _on_windows_mount(path: Path) -> bool:
    if os.name != "posix" or "microsoft" not in os.uname().release.lower():
        return False
    device = path.parent.stat().st_dev
    dev = f"{os.major(device)}:{os.minor(device)}"
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
        for line in mounts:
            mount, fs = line.rstrip().split(" - ", 1)
            if mount.split()[2] == dev:
                return fs.startswith("drvfs ") or (fs.startswith("9p ") and "aname=drvfs" in fs)
    raise OSError(f"Cannot determine filesystem for {path}")


# DrvFS does not forward Linux flock or POSIX byte locks to the Windows kernel.
# Each request byte authorizes one nonblocking attempt. EOF releases an acquired
# lock and also cancels a waiter whose Linux owner has died.
_WINDOWS_LOCK_HELPER = """
$ErrorActionPreference = 'Stop'
$p = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PATH64'))
$reader = [Console]::OpenStandardInput()
$writer = [Console]::OpenStandardOutput()
$f = [IO.File]::Open($p, 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
try {
    while ($reader.ReadByte() -ge 0) {
        try { $f.Lock(0, 1) }
        catch [IO.IOException] {
            if (($_.Exception.GetBaseException().HResult -band 65535) -ne 33) { throw }
            $writer.WriteByte(66)
            $writer.Flush()
            continue
        }
        $writer.WriteByte(76)
        $writer.Flush()
        [void]$reader.ReadByte()
        break
    }
} finally { $f.Dispose() }
"""


def _remaining(deadline: float, path: Path) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError(f"Timed out acquiring lock {path}")
    return left


@contextlib.contextmanager
def _windows_mount_lock(path: Path, deadline: float):
    import base64
    import selectors
    import subprocess

    startup = time.monotonic() + 5.0
    def translate(mode, value):
        return subprocess.check_output(
            ["/usr/bin/wslpath", mode, value], timeout=_remaining(startup, path)
        ).decode("utf-8").removesuffix("\n")

    try:
        native_path = translate("-w", str(path))
        powershell = translate("-u", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"Timed out acquiring lock {path}") from None
    literal = base64.b64encode(native_path.encode("utf-8")).decode("ascii")
    code = _WINDOWS_LOCK_HELPER.replace("PATH64", literal).encode("utf-16-le")
    command = [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
               "-EncodedCommand", base64.b64encode(code).decode("ascii")]
    owner = os.getpid()
    with _FORK_GUARD:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        _OWNER_HANDLES.add(process.stdin)
    reply_deadline = startup
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                process.stdin.write(b"+")
                if not selector.select(_remaining(reply_deadline, path)):
                    raise TimeoutError(f"Timed out acquiring lock {path}")
                reply = process.stdout.read(1)
                if reply == b"L":
                    break
                if reply != b"B":
                    raise OSError(f"Windows lock helper failed for {path}")
                time.sleep(min(0.015, _remaining(deadline, path)))
                reply_deadline = deadline
        yield
    finally:
        process.stdout.close()
        if os.getpid() == owner:
            with _FORK_GUARD:
                _OWNER_HANDLES.discard(process.stdin)
                process.stdin.close()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)


@contextlib.contextmanager
def _native_lock(path: Path, deadline: float):
    owner = os.getpid()
    with _FORK_GUARD:
        handle = path.open("a+b", buffering=0)
        _OWNER_HANDLES.add(handle)
    try:
        if os.name == "nt":
            import msvcrt

            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            with contextlib.suppress(OSError):
                os.fchmod(handle.fileno(), 0o600)

            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

        while True:
            try:
                acquire()
                break
            except (PermissionError, BlockingIOError):
                time.sleep(min(0.015, _remaining(deadline, path)))
        try:
            yield
        finally:
            if os.name != "nt" and os.getpid() == owner:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        with _FORK_GUARD:
            _OWNER_HANDLES.discard(handle)
            handle.close()


@contextlib.contextmanager
def file_lock(lock_path: str | Path, *, timeout: float = 15.0, reentrant: bool = True) -> Iterator[None]:
    """Hold a lock on Windows, POSIX or WSL. A zero timeout permits one attempt.

    On DrvFS the system PowerShell helper gets up to five seconds to start and
    report the first attempt, independently of the contention timeout.
    """
    path = Path(lock_path).resolve()
    if not hasattr(_HELD, "paths"):
        _HELD.paths = set()
    key = (os.getpid(), path)
    if key in _HELD.paths:
        if not reentrant:
            raise TimeoutError(f"Timed out acquiring lock {path}")
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, timeout)
    acquire = _windows_mount_lock if _on_windows_mount(path) else _native_lock
    with acquire(path, deadline):
        _HELD.paths.add(key)
        try:
            yield
        finally:
            _HELD.paths.remove(key)
