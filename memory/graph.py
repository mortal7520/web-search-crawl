"""Ultra-light 3-table SQLite WAL Local Knowledge Graph + Personalized PageRank (HippoRAG 2 core)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from core.env import APP_ROOT
from core.sqlite_util import open_wal

DEFAULT_GRAPH_DB = APP_ROOT / "memory" / "graph.db"

_ENTITY_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "using", "into", "over", "under", "when", "where",
    "http", "https", "www", "com", "org", "net", "html", "json", "true", "false", "null", "none",
})


def extract_lightweight_entities(text: str, *, max_entities: int = 24) -> list[tuple[str, str]]:
    """Fast zero-LLM entity extractor for technical identifiers, CamelCase/Title terms, and CJK phrases."""
    s = str(text or "")
    found: dict[str, str] = {}
    # CamelCase / technical identifiers / product names (e.g., RTX5070Ti, AlphaEngine, Qwen3-VL)
    for m in re.finditer(r"\b[A-Z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+|[A-Z][a-z0-9]+)+\b", s):
        tok = m.group(0).strip()
        if len(tok) >= 3 and tok.lower() not in _ENTITY_STOPWORDS:
            found.setdefault(tok, "TECH")
    # Capitalized multi-word phrases (e.g., "Personalized PageRank", "Vulkan Sidecar")
    for m in re.finditer(r"\b[A-Z][a-z0-9]{2,}(?:\s+[A-Z][a-z0-9]{2,}){1,2}\b", s):
        tok = m.group(0).strip()
        if tok.lower() not in _ENTITY_STOPWORDS:
            found.setdefault(tok, "CONCEPT")
    # CJK 2-6 char noun-like runs
    for m in re.finditer(r"[\u4e00-\u9fff]{2,6}", s):
        tok = m.group(0).strip()
        if tok not in found:
            found[tok] = "CJK_TERM"
    return list(found.items())[:max_entities]


class LocalKnowledgeGraph:
    """Crash-safe 3-table SQLite WAL graph (`entities`, `edges`, `entity_passages`) with sparse PPR."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else Path(os.environ.get("WSC_GRAPH_DB") or DEFAULT_GRAPH_DB)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = open_wal(self.db_path)
        try:
            self._init_schema()
        except BaseException:
            self.db.close()
            raise

    def _init_schema(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS graph_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_name TEXT UNIQUE NOT NULL,
                norm_key TEXT UNIQUE NOT NULL,
                entity_type TEXT DEFAULT 'TERM',
                aliases_json TEXT DEFAULT '[]',
                updated_at REAL NOT NULL
            )"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS edges (
                src_id INT NOT NULL,
                rel TEXT NOT NULL,
                dst_id INT NOT NULL,
                doc_id TEXT NOT NULL,
                weight REAL DEFAULT 1.0,
                PRIMARY KEY (src_id, rel, dst_id, doc_id)
            )"""
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_edges_src_dst ON edges(src_id, dst_id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_edges_dst_src ON edges(dst_id, src_id)")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS entity_passages (
                entity_id INT NOT NULL,
                chunk_id TEXT NOT NULL,
                url TEXT DEFAULT '',
                title TEXT DEFAULT '',
                snippet TEXT DEFAULT '',
                score REAL DEFAULT 1.0,
                PRIMARY KEY (entity_id, chunk_id)
            )"""
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_ep_chunk ON entity_passages(chunk_id)")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS entity_tokens (
                token TEXT NOT NULL,
                entity_id INT NOT NULL,
                PRIMARY KEY (token, entity_id)
            )"""
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_et_token ON entity_tokens(token)")
        self._tokens_checked = False

    @staticmethod
    def _entity_index_tokens(norm_key: str) -> list[str]:
        toks = [t for t in re.findall(r"[a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,6}", norm_key) if len(t) >= 2]
        if norm_key and norm_key not in toks:
            toks.append(norm_key)
        return list(dict.fromkeys(toks))

    def _ensure_token_index_locked(self) -> None:
        if self._tokens_checked:
            return
        self._tokens_checked = True
        has_tok = self.db.execute("SELECT 1 FROM entity_tokens LIMIT 1").fetchone()
        if has_tok is not None:
            return
        rows = self.db.execute("SELECT id, norm_key FROM entities").fetchall()
        if not rows:
            return
        pairs: list[tuple[str, int]] = []
        for eid, nk in rows:
            for tok in self._entity_index_tokens(str(nk or "")):
                pairs.append((tok, int(eid)))
        if pairs:
            self.db.executemany(
                "INSERT OR IGNORE INTO entity_tokens(token, entity_id) VALUES (?, ?)",
                pairs,
            )

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO graph_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def _upsert_entity_locked(self, name: str, etype: str = "TERM") -> int:
        clean = str(name or "").strip()
        norm = clean.lower()
        row = self.db.execute("SELECT id FROM entities WHERE norm_key = ?", (norm,)).fetchone()
        if row:
            return int(row[0])
        cur = self.db.execute(
            "INSERT INTO entities(canonical_name, norm_key, entity_type, aliases_json, updated_at) VALUES (?, ?, ?, '[]', ?)",
            (clean, norm, etype, time.time()),
        )
        eid = int(cur.lastrowid)
        toks = self._entity_index_tokens(norm)
        if toks:
            self.db.executemany(
                "INSERT OR IGNORE INTO entity_tokens(token, entity_id) VALUES (?, ?)",
                [(t, eid) for t in toks],
            )
        return eid

    def ingest_chunk(
        self,
        *,
        chunk_id: str,
        url: str,
        title: str,
        text: str,
        entities: list[tuple[str, str]] | None = None,
        relations: list[tuple[str, str, str]] | None = None,
    ) -> dict[str, Any]:
        ents = entities if entities is not None else extract_lightweight_entities(f"{title} {text}")
        if not ents:
            return {"entities": 0, "edges": 0}
        snip = str(text or "")[:600]
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                eid_map: dict[str, int] = {}
                for name, etype in ents:
                    eid = self._upsert_entity_locked(name, etype)
                    eid_map[name.lower()] = eid
                    self.db.execute(
                        """INSERT INTO entity_passages(entity_id, chunk_id, url, title, snippet, score)
                           VALUES (?, ?, ?, ?, ?, 1.0)
                           ON CONFLICT(entity_id, chunk_id) DO UPDATE SET
                               snippet=excluded.snippet, title=excluded.title, score=score + 0.1""",
                        (eid, str(chunk_id), str(url), str(title)[:240], snip),
                    )
                edge_cnt = 0
                if relations:
                    for src_n, rel, dst_n in relations:
                        s_id = eid_map.get(src_n.lower()) or self._upsert_entity_locked(src_n, "TERM")
                        d_id = eid_map.get(dst_n.lower()) or self._upsert_entity_locked(dst_n, "TERM")
                        if s_id != d_id:
                            self.db.execute(
                                """INSERT INTO edges(src_id, rel, dst_id, doc_id, weight)
                                   VALUES (?, ?, ?, ?, 1.0)
                                   ON CONFLICT(src_id, rel, dst_id, doc_id) DO UPDATE SET weight=weight + 0.5""",
                                (s_id, str(rel or "related"), d_id, str(chunk_id)),
                            )
                            edge_cnt += 1
                else:
                    # Co-occurrence edges among entities sharing the same passage
                    ids = list(dict.fromkeys(eid_map.values()))[:12]
                    for i in range(len(ids)):
                        for j in range(i + 1, len(ids)):
                            self.db.execute(
                                """INSERT INTO edges(src_id, rel, dst_id, doc_id, weight)
                                   VALUES (?, 'co_occurs', ?, ?, 0.6)
                                   ON CONFLICT(src_id, rel, dst_id, doc_id) DO UPDATE SET weight=weight + 0.2""",
                                (ids[i], ids[j], str(chunk_id)),
                            )
                            edge_cnt += 1
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        return {"entities": len(eid_map), "edges": edge_cnt}

    def _match_seed_entities(self, query: str) -> list[int]:
        q_low = str(query or "").strip().lower()
        toks = list(dict.fromkeys(re.findall(r"[a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,6}", q_low)))
        if not toks:
            return []
        with self._lock:
            self._ensure_token_index_locked()
            scores: dict[int, float] = {}
            # 1. Exact norm_key hits (highest weight)
            cand_keys = list(dict.fromkeys([q_low, *toks]))[:64]
            ph_k = ",".join("?" for _ in cand_keys)
            for (eid,) in self.db.execute(
                f"SELECT id FROM entities WHERE norm_key IN ({ph_k})",
                cand_keys,
            ).fetchall():
                ei = int(eid)
                scores[ei] = scores.get(ei, 0.0) + 3.0
            # 2. Indexed token equality hits (no O(N) scan and no substring explosion like 'node1' -> 'node1000')
            tok_slice = toks[:64]
            ph_t = ",".join("?" for _ in tok_slice)
            for (eid,) in self.db.execute(
                f"SELECT entity_id FROM entity_tokens WHERE token IN ({ph_t})",
                tok_slice,
            ).fetchall():
                ei = int(eid)
                scores[ei] = scores.get(ei, 0.0) + 1.0
        # Deterministic ordering: highest token overlap score first, then entity_id ascending
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return [eid for eid, _ in ranked[:64]]

    def cte_neighbors(self, entity_query: str, *, max_hops: int = 2) -> list[dict[str, Any]]:
        """SQLite recursive CTE multi-hop neighborhood fallback."""
        seeds = self._match_seed_entities(entity_query)
        if not seeds:
            return []
        placeholders = ",".join("?" for _ in seeds)
        sql = f"""
        WITH RECURSIVE hop(eid, depth) AS (
            SELECT id, 0 FROM entities WHERE id IN ({placeholders})
            UNION
            SELECT CASE WHEN e.src_id = h.eid THEN e.dst_id ELSE e.src_id END, h.depth + 1
            FROM hop h
            JOIN edges e ON e.src_id = h.eid OR e.dst_id = h.eid
            WHERE h.depth < ?
        )
        SELECT DISTINCT en.id, en.canonical_name, en.entity_type, MIN(hop.depth) AS min_hop
        FROM hop JOIN entities en ON en.id = hop.eid
        GROUP BY en.id
        ORDER BY min_hop ASC, en.canonical_name ASC
        """
        with self._lock:
            rows = self.db.execute(sql, (*seeds, int(max_hops))).fetchall()
        return [
            {"id": int(r[0]), "canonical_name": str(r[1]), "type": str(r[2]), "hop": int(r[3])}
            for r in rows
        ]

    def query_ppr(
        self,
        query: str,
        *,
        top_k: int = 8,
        damping: float = 0.85,
        iterations: int = 12,
    ) -> list[dict[str, Any]]:
        """Run sparse power-iteration Personalized PageRank over bounded 2-hop ego-subgraph."""
        seeds = self._match_seed_entities(query)
        if not seeds:
            return []
        mrl_mod = None
        with contextlib.suppress(Exception):
            from wsc.registry import get_registry

            mrl_mod = get_registry().get_capsule_module("mrl_memory_graph")
        with self._lock:
            if mrl_mod is not None:
                return mrl_mod.query_bounded_ego_ppr(
                    self.db,
                    seeds,
                    top_k=top_k,
                    damping=damping,
                    iterations=iterations,
                )
            ph = ",".join("?" for _ in seeds)
            rows = self.db.execute(
                f"SELECT chunk_id, url, title, snippet, MAX(score) AS sc FROM entity_passages WHERE entity_id IN ({ph}) GROUP BY chunk_id ORDER BY sc DESC LIMIT ?",
                (*seeds, int(top_k)),
            ).fetchall()
            return [
                {"chunk_id": str(r[0]), "url": str(r[1]), "title": str(r[2]), "snippet": str(r[3]), "ppr_score": round(float(r[4] or 0.0), 6)}
                for r in rows
            ]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            e = self.db.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            r = self.db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            p = self.db.execute("SELECT COUNT(*) FROM entity_passages").fetchone()[0]
        return {"db_path": str(self.db_path), "entities": int(e), "edges": int(r), "entity_passages": int(p)}

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(sqlite3.Error, OSError):
                self.db.close()
