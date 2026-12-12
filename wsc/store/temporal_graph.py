"""L4a embedded bi-temporal knowledge graph (Graphiti-style `valid_from`/`valid_until` edges over SQLite WAL — zero Neo4j/Docker RAM tax)."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from wsc.kernel.config import STATE_DIR, sqlite_journal_mode

_LOCK = threading.Lock()


class TemporalGraph:
    """Lightweight bi-temporal fact store: automatically invalidates superseded facts while keeping full history."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else (STATE_DIR / "temporal_graph.db")

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute(f"PRAGMA journal_mode={sqlite_journal_mode(self.db_path)}")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS temporal_edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                valid_from REAL NOT NULL,
                valid_until REAL,
                recorded_at REAL NOT NULL,
                source_url TEXT DEFAULT '',
                archive_ref TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_tg_subj_pred ON temporal_edges(subject, predicate, valid_until);
            """
        )
        conn.commit()
        return conn

    def add_fact(
        self,
        subject: str,
        predicate: str,
        obj: str,
        *,
        valid_from: float | None = None,
        source_url: str = "",
        archive_ref: str = "",
        supersede_existing: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        vf = float(valid_from) if valid_from is not None else now
        s, p, o = subject.strip(), predicate.strip(), obj.strip()
        if not s or not p or not o:
            return {"ok": False, "error": "subject, predicate, and object are required"}
        with _LOCK:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    superseded = 0
                    new_valid_until: float | None = None
                    if supersede_existing:
                        # Close any existing competing interval spanning `vf` (`valid_from <= vf < valid_until`)
                        cur = conn.execute(
                            """UPDATE temporal_edges
                               SET valid_until = ?
                               WHERE subject = ? AND predicate = ? AND object != ?
                                 AND valid_from <= ? AND (valid_until IS NULL OR valid_until > ?)""",
                            (vf, s, p, o, vf, vf),
                        )
                        superseded = int(cur.rowcount or 0)
                        # If a newer fact already exists after `vf` (out-of-order historical insert), bound this interval cleanly!
                        nxt = conn.execute(
                            """SELECT MIN(valid_from) FROM temporal_edges
                               WHERE subject = ? AND predicate = ? AND valid_from > ?""",
                            (s, p, vf),
                        ).fetchone()
                        if nxt and nxt[0] is not None:
                            new_valid_until = float(nxt[0])

                    exists = conn.execute(
                        """SELECT id FROM temporal_edges
                           WHERE subject = ? AND predicate = ? AND object = ?
                             AND valid_from <= ? AND (valid_until IS NULL OR valid_until > ?)""",
                        (s, p, o, vf, vf),
                    ).fetchone()
                    if exists:
                        edge_id = int(exists[0])
                    else:
                        cur2 = conn.execute(
                            """INSERT INTO temporal_edges(subject, predicate, object, valid_from, valid_until, recorded_at, source_url, archive_ref)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (s, p, o, vf, new_valid_until, now, source_url, archive_ref),
                        )
                        edge_id = int(cur2.lastrowid or 0)
                    conn.commit()
                except Exception:
                    with contextlib.suppress(Exception):
                        conn.rollback()
                    raise
        return {"ok": True, "id": edge_id, "superseded": superseded, "valid_from": vf, "valid_until": new_valid_until}

    def query(
        self,
        *,
        subject: str = "",
        predicate: str = "",
        at_time: float | None = None,
        include_history: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if subject:
            clauses.append("subject = ?")
            params.append(subject.strip())
        if predicate:
            clauses.append("predicate = ?")
            params.append(predicate.strip())
        if not include_history:
            t = float(at_time) if at_time is not None else time.time()
            clauses.append("valid_from <= ? AND (valid_until IS NULL OR valid_until > ?)")
            params.extend([t, t])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT id, subject, predicate, object, valid_from, valid_until, recorded_at, source_url, archive_ref FROM temporal_edges {where} ORDER BY valid_from DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        if not self.db_path.is_file():
            return []
        with _LOCK:
            with contextlib.closing(self._connect()) as conn:
                rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r[0],
                "subject": r[1],
                "predicate": r[2],
                "object": r[3],
                "valid_from": r[4],
                "valid_until": r[5],
                "recorded_at": r[6],
                "source_url": r[7],
                "archive_ref": r[8],
            }
            for r in rows
        ]
