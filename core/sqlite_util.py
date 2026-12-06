"""Shared thread-safe SQLite WAL connection helper with per-module owner isolation."""

from __future__ import annotations

import atexit
import contextlib
import sqlite3
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}
_OWNERS: dict[str, set[str]] = {}
_INIT_HASHES: dict[str, set[int]] = {}
_RESOLVED: dict[str, str] = {}


def _resolve_key(path: str | Path) -> tuple[str, Path]:
    raw = str(path)
    key = _RESOLVED.get(raw)
    if key is None:
        p = Path(path).resolve()
        key = str(p)
        if len(_RESOLVED) > 2048:
            _RESOLVED.clear()
        _RESOLVED[raw] = key
        return key, p
    return key, Path(key)


def open_wal(path: str | Path, *, busy_timeout_ms: int = 15000) -> sqlite3.Connection:
    """Open an independently owned connection, including a concurrent first WAL upgrade."""
    timeout = max(0, busy_timeout_ms) / 1000
    db = sqlite3.connect(path, timeout=timeout, isolation_level=None, check_same_thread=False)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                db.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                if (exc.sqlite_errorcode & 255) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA cache_size=-32768")
        with contextlib.suppress(sqlite3.Error):
            db.execute("PRAGMA mmap_size=268435456")
        return db
    except BaseException:
        db.close()
        raise


def connect_wal(
    path: str | Path,
    *,
    owner: str = "default",
    init_sql: tuple[str, ...] = (),
    busy_timeout_ms: int = 10000,
) -> sqlite3.Connection:
    """Return a cached thread-safe SQLite WAL connection tagged with `owner` for isolated teardown."""
    key, p = _resolve_key(path)
    conn = _CONNS.get(key)
    if conn is not None and (not init_sql or hash(init_sql) in _INIT_HASHES.get(key, ())):
        owners = _OWNERS.get(key)
        if owners is not None and owner in owners:
            return conn
    with _LOCK:
        conn = _CONNS.get(key)
        if conn is None:
            p.parent.mkdir(parents=True, exist_ok=True)
            conn = open_wal(p, busy_timeout_ms=busy_timeout_ms)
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
