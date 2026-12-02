"""Append-only SQLite WAL telemetry ledger with OTel-aligned fields and bandit reward scoring."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from core.env import STATE_DIR

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}


def is_enabled(db_path: str | Path | None = None) -> bool:
    """Disable telemetry writes under pytest unless an explicit DB path/override is provided."""
    if db_path is not None:
        return True
    if os.environ.get("WSC_TELEMETRY_DB"):
        return True
    if os.environ.get("WSC_TELEMETRY_DISABLE") in {"1", "true", "yes"}:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def get_ledger_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_p = os.environ.get("WSC_TELEMETRY_DB")
    if env_p:
        return Path(env_p)
    return STATE_DIR / "telemetry.db"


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
            """CREATE TABLE IF NOT EXISTS telemetry_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                trace_id TEXT NOT NULL,
                op TEXT NOT NULL,
                domain_or_platform TEXT NOT NULL,
                domain_tier TEXT DEFAULT '',
                engine TEXT NOT NULL,
                policy TEXT DEFAULT 'auto',
                propensity REAL DEFAULT 1.0,
                cache_hit INT DEFAULT 0,
                challenge_detected INT DEFAULT 0,
                total_ms REAL NOT NULL,
                stage_ms_json TEXT DEFAULT '{}',
                extracted_tokens INT DEFAULT 0,
                boilerplate_est REAL DEFAULT 0.0,
                usable INT DEFAULT 1,
                cost_usd REAL DEFAULT 0.0,
                reward_score REAL DEFAULT 0.0
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tel_op_target_ts ON telemetry_events(op, domain_or_platform, ts)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tel_op_engine_ts ON telemetry_events(op, engine, ts)"
        )
        _CONNS[key] = conn
        return conn


def close_connections() -> None:
    """Close cached SQLite connections (for clean Windows temp-dir teardown in tests)."""
    with _LOCK:
        for conn in list(_CONNS.values()):
            try:
                conn.close()
            except Exception:
                pass
        _CONNS.clear()


def compute_reward(
    *,
    usable: bool,
    quality_score: float | None = None,
    total_ms: float = 0.0,
    cost_usd: float = 0.0,
    blocked: bool = False,
    w_quality: float = 1.0,
    w_latency: float = 0.12,
    w_cost: float = 2.0,
    w_block: float = 1.0,
) -> float:
    """Composite online bandit reward R = w_q*q - w_l*log(1 + ms/100) - w_c*cost - w_b*I[block/empty]."""
    if quality_score is None:
        q = 1.0 if usable else 0.0
    else:
        q = max(0.0, min(1.0, float(quality_score)))
    lat_pen = w_latency * math.log1p(max(0.0, float(total_ms)) / 100.0)
    cost_pen = w_cost * max(0.0, float(cost_usd))
    block_pen = w_block if (blocked or not usable) else 0.0
    return round(w_quality * q - lat_pen - cost_pen - block_pen, 6)


def record_event(
    *,
    op: str,
    domain_or_platform: str,
    engine: str,
    total_ms: float,
    usable: bool = True,
    domain_tier: str = "",
    policy: str = "auto",
    propensity: float = 1.0,
    cache_hit: int = 0,
    challenge_detected: bool = False,
    stage_ms: dict[str, float] | None = None,
    extracted_tokens: int = 0,
    boilerplate_est: float = 0.0,
    cost_usd: float = 0.0,
    quality_score: float | None = None,
    reward_score: float | None = None,
    trace_id: str | None = None,
    ts: float | None = None,
    db_path: str | Path | None = None,
) -> bool:
    """Fail-open append of one OTel-aligned retrieval/crawl telemetry span."""
    if not is_enabled(db_path):
        return False
    try:
        now = float(time.time() if ts is None else ts)
        tid = trace_id or uuid.uuid4().hex[:16]
        rew = (
            float(reward_score)
            if reward_score is not None
            else compute_reward(
                usable=bool(usable),
                quality_score=quality_score,
                total_ms=total_ms,
                cost_usd=cost_usd,
                blocked=bool(challenge_detected),
            )
        )
        conn = _connect(get_ledger_path(db_path))
        with _LOCK:
            conn.execute(
                """INSERT INTO telemetry_events(
                    ts, trace_id, op, domain_or_platform, domain_tier, engine,
                    policy, propensity, cache_hit, challenge_detected, total_ms,
                    stage_ms_json, extracted_tokens, boilerplate_est, usable,
                    cost_usd, reward_score
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    now,
                    tid,
                    str(op or "unknown")[:40],
                    str(domain_or_platform or "unknown")[:200],
                    str(domain_tier or "")[:40],
                    str(engine or "unknown")[:80],
                    str(policy or "auto")[:40],
                    max(0.01, min(1.0, float(propensity))),
                    int(cache_hit),
                    1 if challenge_detected else 0,
                    max(0.0, float(total_ms)),
                    json.dumps(stage_ms or {}, ensure_ascii=False),
                    max(0, int(extracted_tokens)),
                    max(0.0, min(1.0, float(boilerplate_est))),
                    1 if usable else 0,
                    max(0.0, float(cost_usd)),
                    rew,
                ),
            )
        return True
    except Exception:
        return False


def engine_stats(
    op: str,
    domain_or_platform: str | None = None,
    *,
    half_life_hours: float = 24.0,
    window_hours: float = 168.0,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> dict[str, dict[str, float]]:
    """Compute time-decayed EWMA & Discounted UCB1 statistics per engine."""
    if not is_enabled(db_path):
        return {}
    path = get_ledger_path(db_path)
    if not path.exists():
        return {}
    try:
        cur_now = float(time.time() if now is None else now)
        cutoff = cur_now - max(1.0, float(window_hours)) * 3600.0
        half_life_sec = max(60.0, float(half_life_hours) * 3600.0)
        decay_lambda = math.log(2.0) / half_life_sec
        conn = _connect(path)
        with _LOCK:
            if domain_or_platform:
                rows = conn.execute(
                    """SELECT engine, ts, total_ms, usable, challenge_detected, reward_score
                       FROM telemetry_events
                       WHERE op = ? AND domain_or_platform = ? AND ts >= ?
                       ORDER BY ts ASC""",
                    (op, domain_or_platform, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT engine, ts, total_ms, usable, challenge_detected, reward_score
                       FROM telemetry_events
                       WHERE op = ? AND ts >= ?
                       ORDER BY ts ASC""",
                    (op, cutoff),
                ).fetchall()
        acc: dict[str, dict[str, float]] = {}
        for eng, ts, total_ms, usable, chal, rew in rows:
            age = max(0.0, cur_now - float(ts))
            w = math.exp(-decay_lambda * age)
            st = acc.setdefault(
                eng,
                {
                    "count": 0.0,
                    "decayed_n": 0.0,
                    "w_reward": 0.0,
                    "w_usable": 0.0,
                    "w_ms": 0.0,
                    "w_chal": 0.0,
                    "last_ts": 0.0,
                },
            )
            st["count"] += 1.0
            st["decayed_n"] += w
            st["w_reward"] += w * float(rew)
            st["w_usable"] += w * float(usable)
            st["w_ms"] += w * float(total_ms)
            st["w_chal"] += w * float(chal)
            st["last_ts"] = max(st["last_ts"], float(ts))

        out: dict[str, dict[str, float]] = {}
        for eng, st in acc.items():
            dn = max(1e-9, st["decayed_n"])
            out[eng] = {
                "count": int(st["count"]),
                "decayed_n": round(st["decayed_n"], 4),
                "avg_reward": round(st["w_reward"] / dn, 6),
                "usable_rate": round(st["w_usable"] / dn, 4),
                "challenge_rate": round(st["w_chal"] / dn, 4),
                "ewma_ms": round(st["w_ms"] / dn, 2),
                "last_ts": st["last_ts"],
            }
        return out
    except Exception:
        return {}


def daily_cost_usd(
    op: str | None = None,
    *,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> float:
    """Return total recorded API spend over the trailing 24 hours."""
    if not is_enabled(db_path):
        return 0.0
    path = get_ledger_path(db_path)
    if not path.exists():
        return 0.0
    try:
        cur_now = float(time.time() if now is None else now)
        cutoff = cur_now - 86400.0
        conn = _connect(path)
        with _LOCK:
            if op:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM telemetry_events WHERE op = ? AND ts >= ?",
                    (op, cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM telemetry_events WHERE ts >= ?",
                    (cutoff,),
                ).fetchone()
        return round(float(row[0] if row else 0.0), 6)
    except Exception:
        return 0.0


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil((pct / 100.0) * len(sorted_vals)) - 1)))
    return round(float(sorted_vals[idx]), 2)


def summarize(
    *,
    window_hours: float = 24.0,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute p50/p95 stage latencies, usable rate, cache hit rate, and spend summary."""
    path = get_ledger_path(db_path)
    if not is_enabled(db_path) or not path.exists():
        return {"enabled": is_enabled(db_path), "db_path": str(path), "total_events": 0, "by_op": {}, "by_engine": {}}
    try:
        cur_now = float(time.time() if now is None else now)
        cutoff = cur_now - max(0.1, float(window_hours)) * 3600.0
        conn = _connect(path)
        with _LOCK:
            rows = conn.execute(
                """SELECT op, engine, total_ms, usable, cache_hit, challenge_detected, cost_usd, reward_score
                   FROM telemetry_events WHERE ts >= ?""",
                (cutoff,),
            ).fetchall()
        by_op: dict[str, list[tuple]] = {}
        by_engine: dict[str, list[tuple]] = {}
        total_cost = 0.0
        for row in rows:
            by_op.setdefault(row[0], []).append(row)
            by_engine.setdefault(f"{row[0]}:{row[1]}", []).append(row)
            total_cost += float(row[6] or 0.0)

        def _agg(items: list[tuple]) -> dict[str, Any]:
            lats = sorted(float(r[2]) for r in items)
            n = len(items)
            return {
                "count": n,
                "usable_rate": round(sum(int(r[3]) for r in items) / n, 4),
                "cache_hit_rate": round(sum(1 for r in items if int(r[4]) > 0) / n, 4),
                "challenge_rate": round(sum(int(r[5]) for r in items) / n, 4),
                "p50_ms": _percentile(lats, 50.0),
                "p95_ms": _percentile(lats, 95.0),
                "avg_reward": round(sum(float(r[7]) for r in items) / n, 4),
                "cost_usd": round(sum(float(r[6]) for r in items), 6),
            }

        return {
            "enabled": True,
            "db_path": str(path),
            "window_hours": window_hours,
            "total_events": len(rows),
            "total_cost_usd": round(total_cost, 6),
            "by_op": {k: _agg(v) for k, v in sorted(by_op.items())},
            "by_engine": {k: _agg(v) for k, v in sorted(by_engine.items())},
        }
    except Exception as exc:
        return {"enabled": True, "db_path": str(path), "error": f"{type(exc).__name__}: {exc}", "total_events": 0}
