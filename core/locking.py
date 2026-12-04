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

_HELD = threading.local()


@contextlib.contextmanager
def file_lock(lock_path: str | Path, *, timeout: float = 15.0) -> Iterator[None]:
    """Hold a reentrant advisory lock until context exit, with a bounded wait."""
    path = Path(lock_path).resolve()
    if not hasattr(_HELD, "paths"):
        _HELD.paths = set()
    key = (os.getpid(), path)
    if key in _HELD.paths:
        yield
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, timeout)
    # Separate opens contend in the OS even when the callers are in the same process.
    # Closing the handle releases its lock on both platforms, including on exceptions.
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)

            def acquire():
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
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out acquiring lock {path}") from None
                time.sleep(min(0.015, remaining))
        _HELD.paths.add(key)
        try:
            yield
        finally:
            _HELD.paths.remove(key)
            # POSIX children may still have an inherited descriptor after fork.
            if os.name != "nt":
                fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_write_text(path: str | Path, text: str, *, encoding: str = "utf-8") -> Path:
    """Atomically write UTF-8 text via temp file + os.replace (with Windows AV/sharing retry)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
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
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)


def atomic_write_json(path: str | Path, data: Any, *, indent: int | None = 2) -> Path:
    payload = json.dumps(data, ensure_ascii=False, indent=indent) + ("\n" if indent else "")
    return atomic_write_text(path, payload, encoding="utf-8")
