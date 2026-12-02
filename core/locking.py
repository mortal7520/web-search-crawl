"""Cross-platform advisory file locking and atomic JSON/text persistence."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Iterator

_THREAD_LOCKS: dict[str, threading.RLock] = {}
_REGISTRY_LOCK = threading.Lock()


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _REGISTRY_LOCK:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _THREAD_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def file_lock(lock_path: str | Path, *, timeout: float = 15.0) -> Iterator[None]:
    """Cross-process + intra-process advisory lock using msvcrt on Windows, fcntl on POSIX."""
    p = Path(lock_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tlock = _thread_lock_for(p)
    with tlock:
        if os.name == "nt":
            import msvcrt

            with open(p, "a+b") as handle:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                deadline = time.monotonic() + max(0.5, timeout)
                locked = False
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock {p}")
                        time.sleep(0.015)
                try:
                    yield
                finally:
                    if locked:
                        try:
                            handle.seek(0)
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
        else:
            import fcntl

            with open(p, "a+", encoding="utf-8") as handle:
                try:
                    os.chmod(handle.name, 0o600)
                except OSError:
                    pass
                fcntl.flock(handle, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_write_text(path: str | Path, text: str, *, encoding: str = "utf-8") -> Path:
    """Atomically write UTF-8 text via temp file + os.replace (with Windows AV/sharing retry)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.025 * (attempt + 1))
        if last_err is not None:
            raise last_err
        return target
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_json(path: str | Path, data: Any, *, indent: int | None = 2) -> Path:
    payload = json.dumps(data, ensure_ascii=False, indent=indent) + ("\n" if indent else "")
    return atomic_write_text(path, payload, encoding="utf-8")
