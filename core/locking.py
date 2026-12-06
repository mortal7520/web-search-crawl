"""Cross-platform advisory file locking and atomic JSON/text persistence."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

try:
    from wsc_filelock import file_lock
except ModuleNotFoundError as exc:
    if exc.name != "wsc_filelock":
        raise
    # In an uninstalled checkout the shared package lives alongside the standalone deploy CLI.
    from importlib import import_module
    file_lock = import_module("search.agent-reach.managed.wsc_filelock").file_lock


def atomic_write_text(path: str | Path, text: str, *, encoding: str = "utf-8", durable: bool | None = None) -> Path:
    """Atomically write UTF-8 text via temp file + os.replace (with Windows AV/sharing retry)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    eff_durable = (os.environ.get("WSC_DURABLE", "1").strip().lower() not in {"0", "false"}) if durable is None else bool(durable)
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
            if eff_durable:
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
