"""Shared thread-safe SQLite WAL connection helper with per-module owner isolation."""

from __future__ import annotations

import atexit
import contextlib
import sqlite3
import threading
from pathlib import Path

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}
_OWNERS: dict[str, set[str]] = {}
_INIT_HASHES: dict[str, set[int]] = {}


def connect_wal(
    path: str | Path,
    *,
    owner: str = "default",
    init_sql: tuple[str, ...] = (),
    busy_timeout_ms: int = 10000,
) -> sqlite3.Connection:
    """Return a cached thread-safe SQLite WAL connection tagged with `owner` for isolated teardown."""
    p = Path(path).resolve()
    key = str(p)
    with _LOCK:
        conn = _CONNS.get(key)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
            except sqlite3.Error:
                _CONNS.pop(key, None)
                _OWNERS.pop(key, None)
                _INIT_HASHES.pop(key, None)
                conn = None
        if conn is None:
            p.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(p),
                timeout=max(1.0, busy_timeout_ms / 1000.0),
                isolation_level=None,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            _CONNS[key] = conn
            _INIT_HASHES[key] = set()
        _OWNERS.setdefault(key, set()).add(owner)
        if init_sql:
            done = _INIT_HASHES.setdefault(key, set())
            sig = hash(init_sql)
            if sig not in done:
                for stmt in init_sql:
                    conn.execute(stmt)
                done.add(sig)
        return conn


def close_path(path: str | Path) -> None:
    key = str(Path(path).resolve())
    with _LOCK:
        _OWNERS.pop(key, None)
        _INIT_HASHES.pop(key, None)
        conn = _CONNS.pop(key, None)
        if conn is not None:
            with contextlib.suppress(sqlite3.Error, OSError):
                conn.close()


def close_owner(owner: str) -> None:
    """Close only connections belonging exclusively to `owner`, preserving other modules' pools."""
    with _LOCK:
        for key in [k for k, owners in _OWNERS.items() if owner in owners]:
            owners = _OWNERS.get(key)
            if owners is not None:
                owners.discard(owner)
                if owners:
                    continue
            _OWNERS.pop(key, None)
            _INIT_HASHES.pop(key, None)
            conn = _CONNS.pop(key, None)
            if conn is not None:
                with contextlib.suppress(sqlite3.Error, OSError):
                    conn.close()


def close_all() -> None:
    with _LOCK:
        for conn in list(_CONNS.values()):
            with contextlib.suppress(sqlite3.Error, OSError):
                conn.close()
        _CONNS.clear()
        _OWNERS.clear()
        _INIT_HASHES.clear()


atexit.register(close_all)
