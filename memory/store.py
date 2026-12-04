"""Ultra-light compounding local memory: SQLite WAL+FTS5 + tiered sqlite-vec (<50K) / usearch (>=50K) + PPR graph."""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import math
import os
import re
import sqlite3
import struct
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from core.env import APP_ROOT
from crawl.cond_cache import simhash64, simhash_distance
from crawl.models import Page, domain_of, normalize_url

_LOCK = threading.RLock()
_STORES: dict[str, "MemoryStore"] = {}
_LIVE_INSTANCES: "weakref.WeakSet[MemoryStore]" = weakref.WeakSet()
_VEC_DIM = 128
_USEARCH_SWITCH_THRESHOLD = 50_000


def is_enabled(memory_dir: str | Path | None = None) -> bool:
    if memory_dir is not None:
        return True
    if os.environ.get("WSC_MEMORY_DIR"):
        return True
    if os.environ.get("WSC_MEMORY_DISABLE") in {"1", "true", "yes"}:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def default_memory_dir(memory_dir: str | Path | None = None) -> Path:
    if memory_dir is not None:
        return Path(memory_dir)
    env_p = os.environ.get("WSC_MEMORY_DIR")
    if env_p:
        return Path(env_p)
    return APP_ROOT / "memory"


def _embed_hashed(text: str, dim: int = _VEC_DIM) -> list[float]:
    """Deterministic lightweight CJK+Latin signed-projection feature vector (zero external model download)."""
    low = (text or "").lower()
    toks = re.findall(r"[a-z0-9_]{2,}", low)
    cjk = [ch for ch in low if "\u4e00" <= ch <= "\u9fff"]
    if len(cjk) >= 2:
        toks.extend(cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1))
    elif cjk:
        toks.extend(cjk)
    if not toks:
        return [0.0] * dim

    vec = [0.0] * dim
    for tok in toks[:2000]:
        dig = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(dig[:4], "big") % dim
        sign = 1.0 if (dig[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-12:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def _pack_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def _cjk_bigrams(text: str) -> str:
    """Emit space-separated overlapping CJK bigrams for SQLite FTS5 unicode61 tokenization."""
    grams: list[str] = []
    for m in re.finditer(r"[\u4e00-\u9fff]+", text or ""):
        run = m.group(0)
        if len(run) == 1:
            grams.append(run)
        else:
            grams.extend(run[i : i + 2] for i in range(min(len(run) - 1, 2500 - len(grams))))
        if len(grams) >= 2500:
            break
    return " ".join(grams)


def _convex_fuse_rows(
    fts_rows: list[dict[str, Any]],
    vec_rows: list[dict[str, Any]],
    *,
    alpha: float = 0.60,
) -> list[dict[str, Any]]:
    """Fuse lexical FTS5 and dense vector candidate rows using min-max Convex Combination."""
    def _norm_scores(rows: list[dict[str, Any]]) -> dict[tuple[str, int], tuple[dict[str, Any], float]]:
        if not rows:
            return {}
        vals = [float(r.get("score") or 0.0) for r in rows]
        lo, hi = min(vals), max(vals)
        span = hi - lo
        out: dict[tuple[str, int], tuple[dict[str, Any], float]] = {}
        for r, s in zip(rows, vals):
            key = (str(r.get("url_norm") or ""), int(r.get("chunk_idx") or 0))
            ns = 1.0 if span < 1e-12 else (s - lo) / span
            if key not in out or ns > out[key][1]:
                out[key] = (r, ns)
        return out

    lex_map = _norm_scores(fts_rows)
    vec_map = _norm_scores(vec_rows)
    all_keys = list(dict.fromkeys([*lex_map.keys(), *vec_map.keys()]))
    fused: list[dict[str, Any]] = []
    for k in all_keys:
        l_entry = lex_map.get(k)
        v_entry = vec_map.get(k)
        base = dict((l_entry or v_entry)[0])  # type: ignore[index]
        ls = l_entry[1] if l_entry else 0.0
        vs = v_entry[1] if v_entry else 0.0
        base["lex_score"] = round(ls, 6)
        base["vec_score"] = round(vs, 6)
        base["score"] = round(alpha * ls + (1.0 - alpha) * vs, 6)
        fused.append(base)
    fused.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
    return fused


def _chunk_markdown_passages(md: str, *, max_chars: int = 1200, min_chars: int = 20) -> list[dict[str, Any]]:
    """Split normalized Markdown into passages with offsets into the trimmed source."""
    text = str(md or "").strip()
    passages = []
    heading, buffer = "", ""
    group_start = part_start = part_end = 0

    def emit(last: bool = False) -> None:
        stripped = buffer.strip()
        if stripped and (len(stripped) >= min_chars or (last and not passages)):
            source = text[group_start:part_end]
            passages.append({
                "heading": heading,
                "char_start": group_start + len(source) - len(source.lstrip()),
                "char_end": part_end - (len(source) - len(source.rstrip())),
                "text": stripped,
            })

    for separator in re.finditer(r"\n{2,}|\Z", text):
        part = text[part_start:separator.start()]
        if buffer and len(buffer) + len(part) + 2 > max_chars:
            emit()
            buffer = ""
        if buffer:
            buffer += "\n\n" + part
        else:
            group_start = part_start
            buffer = part
            title = re.match(r"^#{1,4}\s+", part.strip())
            if title:
                heading = part.strip()[title.end():][:180]
        part_end, part_start = separator.start(), separator.end()
    emit(last=True)
    return passages


class MemoryStore:
    """Persistent SQLite WAL+FTS5 + tiered sqlite-vec (<50K) / usearch (>=50K) hybrid retrieval memory."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        vector_backend: str = "auto",
        embedding_model_id: str | None = None,
        vec_dim: int = _VEC_DIM,
    ):
        self.root = default_memory_dir(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "index.db"
        self.usearch_path = self.root / "passages.usearch"
        self._lock = threading.RLock()
        self._vec_dim = int(vec_dim)
        self._requested_backend = (vector_backend or "auto").strip().lower()
        self.embedding_model_id = (
            embedding_model_id
            or os.environ.get("WSC_EMBEDDING_MODEL_ID")
            or "hashed-cjk-128d-v2"
        )
        self.db = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._sqlite_vec_loaded = self._try_load_sqlite_vec()
        self._usearch_index = None
        self._usearch_dirty = 0
        _LIVE_INSTANCES.add(self)
        self._active_vector_backend = self._resolve_vector_backend()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._init_schema()
        if self._active_vector_backend == "usearch":
            self._ensure_usearch_index()

    def _try_load_sqlite_vec(self) -> bool:
        try:
            import sqlite_vec

            self.db.enable_load_extension(True)
            sqlite_vec.load(self.db)
            self.db.enable_load_extension(False)
            return True
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                self.db.enable_load_extension(False)
            return False

    def _usearch_available(self) -> bool:
        try:
            import usearch.index  # noqa: F401

            return True
        except Exception:
            return False

    def _resolve_vector_backend(self) -> str:
        if self._requested_backend == "usearch":
            return "usearch" if self._usearch_available() else ("sqlite-vec" if self._sqlite_vec_loaded else "python-cosine")
        if self._requested_backend == "sqlite-vec":
            return "sqlite-vec" if self._sqlite_vec_loaded else ("usearch" if self._usearch_available() else "python-cosine")
        # Auto tier: usearch if existing index file present or >50K passages, else sqlite-vec
        if self.usearch_path.is_file() and self._usearch_available():
            return "usearch"
        with contextlib.suppress(sqlite3.Error):
            cnt = self.db.execute("SELECT COUNT(*) FROM passages").fetchone()[0]
            if int(cnt) >= _USEARCH_SWITCH_THRESHOLD and self._usearch_available():
                return "usearch"
        if self._sqlite_vec_loaded:
            return "sqlite-vec"
        if self._usearch_available():
            return "usearch"
        return "python-cosine"

    def _init_schema(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS memory_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        self.db.execute(
            "INSERT INTO memory_meta(key, value) VALUES ('embedding_model_id', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (self.embedding_model_id,),
        )
        self.db.execute(
            "INSERT INTO memory_meta(key, value) VALUES ('vector_backend', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (self._active_vector_backend,),
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS documents (
                url_norm TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                domain TEXT DEFAULT '',
                title TEXT DEFAULT '',
                sha256 TEXT NOT NULL,
                simhash64 TEXT DEFAULT '',
                etag TEXT DEFAULT '',
                last_modified TEXT DEFAULT '',
                source_engine TEXT DEFAULT '',
                fetched_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                char_count INT DEFAULT 0
            )"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS passages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url_norm TEXT NOT NULL,
                chunk_idx INT NOT NULL,
                heading TEXT DEFAULT '',
                char_start INT DEFAULT 0,
                char_end INT DEFAULT 0,
                text TEXT NOT NULL,
                cjk_grams TEXT DEFAULT '',
                sha256 TEXT NOT NULL
            )"""
        )
        pcols = {r[1] for r in self.db.execute("PRAGMA table_info(passages)").fetchall()}
        if "cjk_grams" not in pcols:
            self.db.execute("ALTER TABLE passages ADD COLUMN cjk_grams TEXT DEFAULT ''")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_passages_url ON passages(url_norm, chunk_idx)")
        ftscols = {r[1] for r in self.db.execute("PRAGMA table_info(passages_fts)").fetchall()}
        if ftscols and "cjk_grams" not in ftscols:
            self.db.execute("DROP TRIGGER IF EXISTS passages_ai")
            self.db.execute("DROP TRIGGER IF EXISTS passages_ad")
            self.db.execute("DROP TABLE IF EXISTS passages_fts")
        self.db.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
                text, heading, url_norm, cjk_grams, content='passages', content_rowid='id'
            )"""
        )
        # Older releases recreated the FTS table without indexing pre-existing passages.
        fts_version = self.db.execute("SELECT value FROM memory_meta WHERE key='passages_fts_version'").fetchone()
        if fts_version is None or "cjk_grams" not in ftscols:
            self.db.create_function("wsc_cjk_bigrams", 1, _cjk_bigrams)
            try:
                self.db.execute(
                    "UPDATE passages SET cjk_grams=wsc_cjk_bigrams(text) "
                    "WHERE cjk_grams='' AND text GLOB '*[一-鿿]*'"
                )
            finally:
                self.db.create_function("wsc_cjk_bigrams", 1, None)
            self.db.execute("INSERT INTO passages_fts(passages_fts) VALUES ('rebuild')")
            self.db.execute("INSERT OR REPLACE INTO memory_meta VALUES ('passages_fts_version', '1')")
        self.db.execute(
            """CREATE TRIGGER IF NOT EXISTS passages_ai AFTER INSERT ON passages BEGIN
                INSERT INTO passages_fts(rowid, text, heading, url_norm, cjk_grams)
                VALUES (new.id, new.text, new.heading, new.url_norm, new.cjk_grams);
            END"""
        )
        self.db.execute(
            """CREATE TRIGGER IF NOT EXISTS passages_ad AFTER DELETE ON passages BEGIN
                INSERT INTO passages_fts(passages_fts, rowid, text, heading, url_norm, cjk_grams)
                VALUES ('delete', old.id, old.text, old.heading, old.url_norm, old.cjk_grams);
            END"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url_norm TEXT NOT NULL,
                passage_id INT,
                claim_text TEXT NOT NULL,
                status TEXT DEFAULT 'cited',
                created_at REAL NOT NULL
            )"""
        )
        if self._sqlite_vec_loaded:
            self.db.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS passage_vecs USING vec0(passage_id INTEGER PRIMARY KEY, embedding float[{self._vec_dim}])"
            )

    def _ensure_usearch_index(self):
        if self._usearch_index is not None:
            return self._usearch_index
        try:
            from usearch.index import Index

            idx = Index(ndim=self._vec_dim, metric="cos", dtype="f32")
            if self.usearch_path.is_file():
                idx.load(str(self.usearch_path))
            self._usearch_index = idx
            return idx
        except Exception:
            return None

    def _save_usearch_index(self) -> None:
        if self._usearch_index is None:
            return
        try:
            tmp = self.usearch_path.with_suffix(".usearch.tmp")
            self._usearch_index.save(str(tmp))
            tmp.replace(self.usearch_path)
        except Exception:
            with contextlib.suppress(OSError, RuntimeError):
                self._usearch_index.save(str(self.usearch_path))

    def _embed_batch(self, texts: list[str], *, is_query: bool = False) -> list[list[float]]:
        if not texts:
            return []
        mrl_mod = None
        with contextlib.suppress(Exception):
            from wsc.registry import get_registry

            mrl_mod = get_registry().get_capsule_module("mrl_memory_graph")

        llama_url = os.environ.get("WSC_LLAMA_EMBED_URL")
        if llama_url and not os.environ.get("PYTEST_CURRENT_TEST"):
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                from gpu.llama_sidecar import LlamaSidecarClient

                inputs = [mrl_mod.format_asymmetric_query(t) if (is_query and mrl_mod) else t for t in texts]
                vecs = LlamaSidecarClient(base_url=llama_url, timeout=12.0).embed(inputs)
                if vecs and len(vecs) == len(texts):
                    if mrl_mod:
                        aligned = [mrl_mod.mrl_slice_and_normalize(v, self._vec_dim) for v in vecs]
                        if all(a is not None for a in aligned):
                            return [a for a in aligned if a is not None]
                    elif all(len(v) == self._vec_dim for v in vecs):
                        return vecs
        return [_embed_hashed(t, dim=self._vec_dim) for t in texts]

    def _embed_text(self, text: str, *, is_query: bool = False) -> list[float]:
        return self._embed_batch([text], is_query=is_query)[0]

    def _upsert_vectors(self, old_ids: list[int], new_items: list[tuple[int, list[float]]]) -> bool:
        if self._active_vector_backend == "sqlite-vec" and self._sqlite_vec_loaded:
            try:
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    self.db.executemany("DELETE FROM passage_vecs WHERE passage_id = ?", ((pid,) for pid in old_ids))
                    # A concurrent store can supersede these passages while embeddings are computed.
                    inserted = self.db.executemany(
                        """INSERT OR REPLACE INTO passage_vecs(passage_id, embedding)
                           SELECT id, ? FROM passages WHERE id = ?""",
                        ((_pack_f32(vec), pid) for pid, vec in new_items),
                    )
                return inserted.rowcount == len(new_items)
            except Exception:
                return False

        if self._active_vector_backend == "usearch":
            idx = self._ensure_usearch_index()
            if idx is None:
                return False
            try:
                import numpy as np

                for oid in old_ids:
                    with contextlib.suppress(KeyError, ValueError, RuntimeError):
                        idx.remove(int(oid))
                for pid, vec in new_items:
                    idx.add(int(pid), np.asarray(vec, dtype=np.float32))
                self._usearch_dirty += len(new_items)
                # Dirty-watermark checkpointing avoids O(N^2) full HNSW disk rewrite on every single page!
                if self._usearch_dirty >= 2000 or not self.usearch_path.is_file():
                    self._save_usearch_index()
                    self._usearch_dirty = 0
                return True
            except Exception:
                return False
        return False

    def _search_vectors(self, qvec: list[float], *, k: int, min_ts: float, domain: str | None = None) -> list[dict[str, Any]]:
        matches: list[tuple[int, float]] = []
        if self._active_vector_backend == "sqlite-vec" and self._sqlite_vec_loaded:
            try:
                rows = self.db.execute(
                    "SELECT passage_id, distance FROM passage_vecs WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                    (_pack_f32(qvec), max(1, int(k))),
                ).fetchall()
                matches = [(int(r[0]), float(r[1])) for r in rows]
            except Exception:
                matches = []
        elif self._active_vector_backend == "usearch":
            idx = self._ensure_usearch_index()
            if idx is not None and len(idx) > 0:
                try:
                    import numpy as np

                    res = idx.search(np.asarray(qvec, dtype=np.float32), min(max(1, int(k)), len(idx)))
                    for m in res:
                        matches.append((int(m.key), float(m.distance)))
                except Exception:
                    matches = []

        if not matches:
            return []
        pids = [m[0] for m in matches]
        dist_map = {m[0]: m[1] for m in matches}
        placeholders = ",".join("?" for _ in pids)
        sql = f"""SELECT p.id, p.url_norm, p.chunk_idx, p.heading, p.text, d.title, d.fetched_at, d.domain
                  FROM passages p
                  JOIN documents d ON d.url_norm = p.url_norm
                  WHERE p.id IN ({placeholders}) AND d.fetched_at >= ?"""
        params: list[Any] = [*pids, min_ts]
        if domain:
            sql += " AND d.domain = ?"
            params.append(domain.lower().strip())
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            pid = int(r[0])
            dist = max(0.0, float(dist_map.get(pid, 1.0)))
            out.append({
                "passage_id": pid,
                "url": str(r[1]),
                "url_norm": str(r[1]),
                "chunk_idx": int(r[2]),
                "heading": str(r[3]),
                "snippet": str(r[4])[:800],
                "text": str(r[4]),
                "title": str(r[5] or r[1]),
                "fetched_at": float(r[6]),
                "score": 1.0 / (1.0 + dist),
            })
        out.sort(key=lambda x: x["score"], reverse=True)
        return out

    def ingest_page(self, page: Page, *, now: float | None = None) -> dict[str, Any]:
        """Ingest a clean public `Page`, skipping unchanged SHA-256 / near-identical SimHash updates."""
        if not page.content_signals.allow_persistent_storage:
            return {"ingested": False, "reason": "retention_disallowed"}
        body = (page.markdown or page.text or "").strip()
        if not page.ok() or len(body) < 20:
            return {"ingested": False, "reason": "empty_or_failed"}
        norm = normalize_url(page.url) or page.url
        dom = domain_of(norm)
        digest = hashlib.sha256(body.encode("utf-8", "ignore")).hexdigest()
        cur_now = float(time.time() if now is None else now)

        with self._lock:
            same_page = {"ingested": False, "dedup_unchanged": True, "url_norm": norm, "sha256": digest}
            # One conditional write both checks the digest and refreshes the exact version seen.
            if self.db.execute(
                "UPDATE documents SET updated_at = ? WHERE url_norm = ? AND sha256 = ?",
                (cur_now, norm, digest),
            ).rowcount:
                return same_page

            sh64 = simhash64(body)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                prev = self.db.execute(
                    "SELECT sha256, simhash64 FROM documents WHERE url_norm = ?", (norm,)
                ).fetchone()
                if prev and (prev[0] == digest or simhash_distance(prev[1] or "", sh64) <= 1):
                    self.db.execute("UPDATE documents SET updated_at = ? WHERE url_norm = ?", (cur_now, norm))
                    return same_page

                passages = _chunk_markdown_passages(body)
                self.db.execute(
                    """INSERT INTO documents(
                        url_norm, url, domain, title, sha256, simhash64,
                        etag, last_modified, source_engine, fetched_at, updated_at, char_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url_norm) DO UPDATE SET
                        title=excluded.title,
                        sha256=excluded.sha256,
                        simhash64=excluded.simhash64,
                        etag=excluded.etag,
                        last_modified=excluded.last_modified,
                        source_engine=excluded.source_engine,
                        fetched_at=excluded.fetched_at,
                        updated_at=excluded.updated_at,
                        char_count=excluded.char_count""",
                    (
                        norm,
                        page.url,
                        dom,
                        str(page.title or "")[:300],
                        digest,
                        sh64,
                        str(page.meta.get("etag") or "")[:256],
                        str(page.meta.get("last_modified") or "")[:256],
                        str(page.engine or "")[:40],
                        cur_now,
                        cur_now,
                        len(body),
                    ),
                )
                mrl_mod = None
                with contextlib.suppress(Exception):
                    from wsc.registry import get_registry

                    mrl_mod = get_registry().get_capsule_module("mrl_memory_graph")

                old_ids = [row[0] for row in self.db.execute("SELECT id FROM passages WHERE url_norm = ?", (norm,))]
                self.db.execute("DELETE FROM passages WHERE url_norm = ?", (norm,))
                inserted_pids: list[int] = []
                ctx_texts: list[str] = []
                for idx, psg in enumerate(passages):
                    psg_sha = hashlib.sha256(psg["text"].encode("utf-8", "ignore")).hexdigest()[:16]
                    ctx_body = (
                        mrl_mod.build_ast_contextual_text(
                            title=page.title or "",
                            domain=dom,
                            heading=psg["heading"],
                            chunk_text=psg["text"],
                        )
                        if mrl_mod
                        else psg["text"]
                    )
                    cjk_str = _cjk_bigrams(ctx_body)
                    cur = self.db.execute(
                        """INSERT INTO passages(url_norm, chunk_idx, heading, char_start, char_end, text, cjk_grams, sha256)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            norm,
                            idx,
                            psg["heading"],
                            int(psg["char_start"]),
                            int(psg["char_end"]),
                            psg["text"],
                            cjk_str,
                            psg_sha,
                        ),
                    )
                    inserted_pids.append(int(cur.lastrowid))
                    ctx_texts.append(ctx_body)

            batch_vecs = self._embed_batch(ctx_texts, is_query=False)
            new_vec_items = list(zip(inserted_pids, batch_vecs))
            vec_ok = self._upsert_vectors(old_ids, new_vec_items)

        return {
            "ingested": True,
            "url_norm": norm,
            "passages": len(passages),
            "sha256": digest,
            "vector_backend": self._active_vector_backend,
            "vector_ready": vec_ok,
        }

    def record_claim(self, url_norm: str, claim_text: str, *, passage_id: int | None = None, status: str = "cited") -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO claims(url_norm, passage_id, claim_text, status, created_at) VALUES (?, ?, ?, ?, ?)",
                (url_norm, passage_id, str(claim_text or "")[:1000], status, time.time()),
            )

    def hybrid_query(
        self,
        query: str,
        *,
        top_k: int = 8,
        max_age_days: float | None = None,
        domain: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Run hybrid SQLite FTS5 BM25 + tiered sqlite-vec/usearch vector search fused via Convex Combination."""
        q = str(query or "").strip()
        if not q:
            return {"state": "rejected", "items": [], "results": [], "count": 0}
        cur_now = float(time.time() if now is None else now)
        min_ts = (cur_now - float(max_age_days) * 86400.0) if max_age_days is not None else 0.0

        # 1. Lexical pass via FTS5 (ASCII words + CJK bigram expansion)
        fts_terms: list[str] = []
        for m in re.finditer(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]+", q):
            tok = m.group(0)
            if "\u4e00" <= tok[0] <= "\u9fff":
                fts_terms.extend(_cjk_bigrams(tok).split())
            else:
                fts_terms.append(tok)
        fts_terms = list(dict.fromkeys(fts_terms))[:16]
        fts_rows: list[dict[str, Any]] = []
        if fts_terms:
            fts_expr = " OR ".join(f'"{t}"' for t in fts_terms)
            sql = """SELECT p.id, p.url_norm, p.chunk_idx, p.heading, p.text, p.sha256,
                            d.title, d.fetched_at, -bm25(passages_fts) AS lex_score
                     FROM passages_fts
                     JOIN passages p ON p.id = passages_fts.rowid
                     JOIN documents d ON d.url_norm = p.url_norm
                     WHERE passages_fts MATCH ? AND d.fetched_at >= ?"""
            params: list[Any] = [fts_expr, min_ts]
            if domain:
                sql += " AND d.domain = ?"
                params.append(domain.lower().strip())
            sql += " ORDER BY lex_score DESC LIMIT ?"
            params.append(max(20, top_k * 3))
            with self._lock:
                try:
                    raw = self.db.execute(sql, params).fetchall()
                except Exception:
                    raw = []
            for r in raw:
                fts_rows.append({
                    "passage_id": int(r[0]),
                    "url": str(r[1]),
                    "url_norm": str(r[1]),
                    "chunk_idx": int(r[2]),
                    "heading": str(r[3]),
                    "snippet": str(r[4])[:800],
                    "text": str(r[4]),
                    "title": str(r[6] or r[1]),
                    "fetched_at": float(r[7]),
                    "score": float(r[8]),
                })

        # 2. Vector pass via sqlite-vec / usearch (with asymmetric instruction prefix when Qwen3 active)
        qvec = self._embed_text(q, is_query=True)
        vec_rows = self._search_vectors(qvec, k=max(20, top_k * 3), min_ts=min_ts, domain=domain)

        # 3. Fuse FTS5 + Vector via Convex Combination
        fused = _convex_fuse_rows(fts_rows, vec_rows, alpha=0.60) if (fts_rows or vec_rows) else []
        items = fused[: max(1, int(top_k))]
        backends = []
        if fts_rows:
            backends.append("fts5")
        if vec_rows:
            backends.append(self._active_vector_backend)
        return {
            "state": "read_ok",
            "query": q,
            "count": len(items),
            "items": items,
            "results": items,
            "backends_used": backends,
            "vector_backend": self._active_vector_backend,
        }

    def search(self, query: str, *, limit: int = 8, domain: str | None = None) -> dict[str, Any]:
        return self.hybrid_query(query, top_k=limit, domain=domain)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            docs = self.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            psgs = self.db.execute("SELECT COUNT(*) FROM passages").fetchone()[0]
            clms = self.db.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
        vec_ready = (
            (self._active_vector_backend == "sqlite-vec" and self._sqlite_vec_loaded)
            or (self._active_vector_backend == "usearch" and self._ensure_usearch_index() is not None)
        )
        return {
            "root": str(self.root),
            "documents": int(docs),
            "pages": int(docs),
            "passages": int(psgs),
            "claims": int(clms),
            "vector_backend": self._active_vector_backend,
            "vector_ready": bool(vec_ready),
            "embedding_model_id": self.embedding_model_id,
        }

    def close(self) -> None:
        with self._lock:
            if self._active_vector_backend == "usearch" and self._usearch_index is not None:
                self._save_usearch_index()
            with contextlib.suppress(sqlite3.Error, OSError):
                self.db.close()
            self._usearch_index = None


def get_store(memory_dir: str | Path | None = None) -> MemoryStore | None:
    if not is_enabled(memory_dir):
        return None
    root = str(default_memory_dir(memory_dir).resolve())
    with _LOCK:
        st = _STORES.get(root)
        if st is None:
            st = MemoryStore(root)
            _STORES[root] = st
        return st


def ingest_page(page: Page, *, memory_dir: str | Path | None = None) -> dict[str, Any]:
    st = get_store(memory_dir)
    if st is None:
        return {"ingested": False, "reason": "disabled"}
    return st.ingest_page(page)


def hybrid_query(query: str, *, top_k: int = 8, max_age_days: float | None = None, memory_dir: str | Path | None = None) -> dict[str, Any]:
    st = get_store(memory_dir)
    if st is None:
        return {"state": "unavailable", "items": [], "results": [], "count": 0}
    return st.hybrid_query(query, top_k=top_k, max_age_days=max_age_days)


def close_stores() -> None:
    with _LOCK:
        for st in list(_STORES.values()):
            st.close()
        _STORES.clear()
    for inst in list(_LIVE_INSTANCES):
        with contextlib.suppress(Exception):
            if getattr(inst, "_usearch_dirty", 0) > 0:
                inst._save_usearch_index()
                inst._usearch_dirty = 0


atexit.register(close_stores)
