"""Shared thread-safe SQLite WAL connection helper for WebSearchCrawl V2."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}


def connect_wal(path: str | Path, *, busy_timeout_ms: int = 10000) -> sqlite3.Connection:
    """Return a cached thread-safe SQLite WAL connection with consistent PRAGMAs."""
    p = Path(path).resolve()
    key = str(p)
    with _LOCK:
        conn = _CONNS.get(key)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                _CONNS.pop(key, None)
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
        return conn


def close_path(path: str | Path) -> None:
    key = str(Path(path).resolve())
    with _LOCK:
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
