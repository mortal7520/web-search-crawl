"""Per-domain engine affinity policy backed by SQLite WAL with bounded degradation exploration."""

from __future__ import annotations

import os
import random
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from core.env import STATE_DIR
from .models import domain_of

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}

TIER_ORDER = ("http", "pool", "scrapling", "c4ai", "browser")


def is_enabled(db_path: str | Path | None = None) -> bool:
    if db_path is not None:
        return True
    if os.environ.get("WSC_AFFINITY_DB"):
        return True
    if os.environ.get("WSC_AFFINITY_DISABLE") in {"1", "true", "yes"}:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def get_affinity_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_p = os.environ.get("WSC_AFFINITY_DB")
    if env_p:
        return Path(env_p)
    return STATE_DIR / "domain_affinity.db"


def _connect(path: Path) -> sqlite3.Connection:
    key = str(path.resolve())
    with _LOCK:
        conn = _CONNS.get(key)
        if conn is not None:
            return conn
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS domain_affinity (
                domain TEXT PRIMARY KEY,
                preferred_tier TEXT NOT NULL,
                extraction_mode TEXT DEFAULT 'auto',
                challenge_rate REAL DEFAULT 0.0,
                first_try_ok_rate REAL DEFAULT 1.0,
                ewma_latency_ms REAL DEFAULT 0.0,
                sample_count INT DEFAULT 0,
                updated_at REAL NOT NULL,
                ttl_until REAL NOT NULL
            )"""
        )
        _CONNS[key] = conn
        return conn


def close_connections() -> None:
    with _LOCK:
        for conn in list(_CONNS.values()):
            try:
                conn.close()
            except Exception:
                pass
        _CONNS.clear()


def choose_tier(
    url: str,
    *,
    explore_prob: float = 0.05,
    db_path: str | Path | None = None,
    now: float | None = None,
    rng: random.Random | None = None,
) -> tuple[str, bool]:
    """Return `(preferred_tier, is_explore_probe)` for `url`'s domain."""
    if not is_enabled(db_path):
        return "http", False
    dom = domain_of(url)
    if not dom:
        return "http", False
    path = get_affinity_path(db_path)
    if not path.exists():
        return "http", False
    try:
        cur_now = float(time.time() if now is None else now)
        conn = _connect(path)
        with _LOCK:
            row = conn.execute(
                "SELECT preferred_tier, ttl_until FROM domain_affinity WHERE domain = ?",
                (dom,),
            ).fetchone()
        if not row:
            return "http", False
        tier, ttl_until = str(row[0] or "http"), float(row[1] or 0.0)
        if tier not in TIER_ORDER or cur_now > ttl_until:
            return "http", False
        if tier != "http" and explore_prob > 0.0:
            r = (rng or random).random()
            if r < explore_prob:
                return "http", True
        return tier, False
    except Exception:
        return "http", False


def record_outcome(
    url: str,
    tier: str,
    *,
    ok: bool,
    challenged: bool = False,
    js_only: bool = False,
    latency_ms: float = 0.0,
    extraction_mode: str | None = None,
    ttl_sec: float = 86400.0,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> str:
    """Update EWMA domain metrics and promote/demote `preferred_tier`."""
    dom = domain_of(url)
    if not dom or not is_enabled(db_path):
        return tier if tier in TIER_ORDER else "http"
    cur_tier = tier if tier in TIER_ORDER else "http"
    cur_now = float(time.time() if now is None else now)
    alpha = 0.30
    try:
        conn = _connect(get_affinity_path(db_path))
        with _LOCK:
            row = conn.execute(
                """SELECT preferred_tier, extraction_mode, challenge_rate, first_try_ok_rate,
                          ewma_latency_ms, sample_count
                   FROM domain_affinity WHERE domain = ?""",
                (dom,),
            ).fetchone()
            if row:
                prev_tier, prev_mode, prev_chal, prev_ok, prev_ms, prev_n = row
                chal_rate = (1.0 - alpha) * float(prev_chal) + alpha * (1.0 if challenged else 0.0)
                ok_rate = (1.0 - alpha) * float(prev_ok) + alpha * (1.0 if ok else 0.0)
                ewma_ms = (1.0 - alpha) * float(prev_ms) + alpha * max(0.0, float(latency_ms))
                n = int(prev_n) + 1
                mode = extraction_mode or str(prev_mode or "auto")
                next_tier = str(prev_tier or cur_tier)
            else:
                chal_rate = 1.0 if challenged else 0.0
                ok_rate = 1.0 if ok else 0.0
                ewma_ms = max(0.0, float(latency_ms))
                n = 1
                mode = extraction_mode or "auto"
                next_tier = cur_tier

            if ok and not challenged and not js_only:
                next_tier = cur_tier
            elif cur_tier == "http" and js_only and not challenged:
                next_tier = "pool"
            elif challenged:
                if cur_tier in {"http", "pool"}:
                    next_tier = "scrapling"
                elif cur_tier == "scrapling":
                    next_tier = "browser"
                else:
                    next_tier = "browser"
            elif not ok:
                idx = TIER_ORDER.index(cur_tier)
                next_tier = TIER_ORDER[min(len(TIER_ORDER) - 1, idx + 1)]

            conn.execute(
                """INSERT INTO domain_affinity(
                    domain, preferred_tier, extraction_mode, challenge_rate,
                    first_try_ok_rate, ewma_latency_ms, sample_count, updated_at, ttl_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    preferred_tier=excluded.preferred_tier,
                    extraction_mode=excluded.extraction_mode,
                    challenge_rate=excluded.challenge_rate,
                    first_try_ok_rate=excluded.first_try_ok_rate,
                    ewma_latency_ms=excluded.ewma_latency_ms,
                    sample_count=excluded.sample_count,
                    updated_at=excluded.updated_at,
                    ttl_until=excluded.ttl_until""",
                (
                    dom,
                    next_tier,
                    mode,
                    round(chal_rate, 4),
                    round(ok_rate, 4),
                    round(ewma_ms, 2),
                    n,
                    cur_now,
                    cur_now + max(60.0, float(ttl_sec)),
                ),
            )
            return next_tier
    except Exception:
        return cur_tier


def get_domain_record(url_or_domain: str, *, db_path: str | Path | None = None) -> dict[str, Any] | None:
    if not is_enabled(db_path):
        return None
    dom = domain_of(url_or_domain) if "://" in url_or_domain else url_or_domain.lower().strip()
    path = get_affinity_path(db_path)
    if not dom or not path.exists():
        return None
    try:
        conn = _connect(path)
        with _LOCK:
            row = conn.execute(
                """SELECT domain, preferred_tier, extraction_mode, challenge_rate,
                          first_try_ok_rate, ewma_latency_ms, sample_count, updated_at, ttl_until
                   FROM domain_affinity WHERE domain = ?""",
                (dom,),
            ).fetchone()
        if not row:
            return None
        return {
            "domain": row[0],
            "preferred_tier": row[1],
            "extraction_mode": row[2],
            "challenge_rate": row[3],
            "first_try_ok_rate": row[4],
            "ewma_latency_ms": row[5],
            "sample_count": row[6],
            "updated_at": row[7],
            "ttl_until": row[8],
        }
    except Exception:
        return None
