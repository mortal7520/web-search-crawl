"""L3 Discounted UCB1 BanditRouter with 24h exponential decay and quality-weighted rewards (SQLite WAL)."""

from __future__ import annotations

import contextlib
import math
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.kernel.config import STATE_DIR, sqlite_journal_mode

_LOCK = threading.Lock()
_HALF_LIFE_SEC = 86400.0


class BanditRouter:
    """Discounted UCB1 engine ranker prioritizing clean domain diversity & low latency (not raw noisy count)."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else (STATE_DIR / "search_bandit.db")

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.execute(f"PRAGMA journal_mode={sqlite_journal_mode(self.db_path)}")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bandit_arms (
                bucket TEXT NOT NULL,
                arm TEXT NOT NULL,
                pulls REAL NOT NULL,
                reward_sum REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (bucket, arm)
            )
            """
        )
        return conn

    @staticmethod
    def decay(val: float, dt: float, *, half_life: float = _HALF_LIFE_SEC) -> float:
        if dt <= 0:
            return val
        return val * (0.5 ** (dt / half_life))

    def record(self, arm: str, *, bucket: str, rows: list[dict[str, Any]], elapsed_sec: float) -> float:
        """Compute quality reward in [0, 1] from unique domains, snippet richness, and latency."""
        if not rows:
            reward = 0.0
        else:
            domains = {(urllib.parse.urlsplit(str(r.get("url") or "")).hostname or "").lower() for r in rows}
            domains.discard("")
            rich = sum(1 for r in rows if len(str(r.get("snippet") or "")) >= 30) / max(1, len(rows))
            div = min(1.0, len(domains) / 5.0)
            lat_factor = 1.0 / (1.0 + max(0.0, elapsed_sec) / 8.0)
            reward = round(max(0.05, min(1.0, (0.55 * div + 0.45 * rich) * lat_factor)), 4)
        now = time.time()
        try:
            with _LOCK:
                with contextlib.closing(self._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute("SELECT pulls, reward_sum, updated_at FROM bandit_arms WHERE bucket = ? AND arm = ?", (bucket, arm)).fetchone()
                        if row:
                            dt = max(0.0, now - float(row[2]))
                            pulls = self.decay(float(row[0]), dt) + 1.0
                            rsum = self.decay(float(row[1]), dt) + reward
                        else:
                            pulls, rsum = 1.0, reward
                        conn.execute(
                            "INSERT OR REPLACE INTO bandit_arms(bucket, arm, pulls, reward_sum, updated_at) VALUES (?, ?, ?, ?, ?)",
                            (bucket, arm, pulls, rsum, now),
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        with contextlib.suppress(Exception):
                            conn.execute("ROLLBACK")
                        raise
        except Exception:
            pass
        return reward

    def rank_arms(self, arms: list[str], *, bucket: str = "en") -> list[str]:
        if len(arms) <= 1:
            return list(arms)
        now = time.time()
        stats: dict[str, tuple[float, float]] = {}
        try:
            with _LOCK:
                if self.db_path.is_file():
                    with contextlib.closing(self._connect()) as conn:
                        for arm, pulls, rsum, upd in conn.execute(
                            "SELECT arm, pulls, reward_sum, updated_at FROM bandit_arms WHERE bucket = ?",
                            (bucket,),
                        ).fetchall():
                            dt = max(0.0, now - float(upd))
                            stats[str(arm)] = (self.decay(float(pulls), dt), self.decay(float(rsum), dt))
        except Exception:
            return list(arms)

        total_pulls = sum(p for p, _ in stats.values()) + 1.0

        def _ucb(arm: str) -> float:
            p, r = stats.get(arm, (0.0, 0.0))
            if p < 0.25:
                return 10.0  # Explore untried/stale arms first
            return (r / p) + 0.65 * math.sqrt(math.log(total_pulls + 1.0) / p)

        return sorted(arms, key=_ucb, reverse=True)
