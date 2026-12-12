"""L4a Hybrid semantic + BM25 memory over LanceDB (`passages_v4` backward-compatible with live `D:\\money` data, zero LIKE wildcard injection, locked atomic upserts, deferred index rebuild, and cross-embedder FTS visibility)."""

from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from pathlib import Path
from typing import Any

import lancedb
from lancedb.rerankers import RRFReranker
import pyarrow as pa

from wsc.gpu import get_sidecar
from wsc.kernel.config import MEMORY_DIR, file_lock
from wsc.kernel.registry import is_module_enabled

_VEC_DIM = 512
_TABLE_NAME = "passages_v4"
_SCHEMA = pa.schema([
    pa.field("id", pa.string()),
    pa.field("url", pa.string()),
    pa.field("title", pa.string()),
    pa.field("text", pa.string()),
    pa.field("embedder", pa.string()),
    pa.field("ts", pa.float64()),
    pa.field("vector", pa.list_(pa.float32(), _VEC_DIM)),
])
_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: dict[str, threading.RLock] = {}


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


def _l2_slice(vec: list[float], dim: int = _VEC_DIM) -> list[float]:
    v = [float(x) for x in vec[:dim]]
    if len(v) < dim:
        v.extend([0.0] * (dim - len(v)))
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm > 1e-12 else v


def _fallback_embed(text: str, dim: int = _VEC_DIM) -> list[float]:
    low = (text or "").lower()
    toks = re.findall(r"[a-z0-9_]{2,}", low)
    cjk = [c for c in low if "\u4e00" <= c <= "\u9fff"]
    toks.extend(cjk[i] + cjk[i + 1] for i in range(max(0, len(cjk) - 1)))
    if not toks and cjk:
        toks = cjk
    vec = [0.0] * dim
    for tok in toks[:2000]:
        dig = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        vec[int.from_bytes(dig[:4], "big") % dim] += 1.0 if (dig[4] & 1) == 0 else -1.0
    return _l2_slice(vec, dim)


def _chunk_text(text: str, *, max_chars: int = 1000, overlap: int = 120) -> list[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    step = max(200, max_chars - overlap)
    units: list[str] = []
    for p in (x.strip() for x in re.split(r"\n{2,}", clean) if x.strip()):
        if len(p) <= max_chars:
            units.append(p)
        else:
            for start in range(0, len(p), step):
                part = p[start : start + max_chars].strip()
                if part:
                    units.append(part)
                if start + max_chars >= len(p):
                    break
    chunks: list[str] = []
    buf = ""
    for u in units:
        if len(buf) + len(u) + 2 <= max_chars:
            buf = f"{buf}\n\n{u}".strip() if buf else u
        else:
            if buf:
                chunks.append(buf)
            buf = u
    if buf:
        chunks.append(buf)
    return chunks


def _sql_quote(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


class MemoryStore:
    """Thread-safe LanceDB wrapper preserving `passages_v4` compatibility, preventing wildcard injection, and ensuring cross-embedder FTS recall."""

    def __init__(self, db_dir: str | Path | None = None) -> None:
        self.db_dir = Path(db_dir) if db_dir else MEMORY_DIR
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self._lock = _lock_for(self.db_dir)
        self._dirty_writes = 0
        with self._lock:
            self.db = lancedb.connect(str(self.db_dir))
            if _TABLE_NAME in self.db.list_tables().tables:
                self.table = self.db.open_table(_TABLE_NAME)
            else:
                self.table = self.db.create_table(_TABLE_NAME, schema=_SCHEMA)

    def _embed(self, texts: list[str], *, is_query: bool = False) -> tuple[list[list[float]], str]:
        try:
            sc = get_sidecar("embed", timeout=20.0)
            if sc is not None:
                inputs = [f"Instruct: Retrieve relevant passages.\nQuery: {t}" if is_query else t for t in texts]
                raw = sc.embed(inputs)
                if raw and len(raw) == len(texts):
                    return [_l2_slice(v, _VEC_DIM) for v in raw], "rtx_vulkan:Qwen3-Embedding-0.6B"
        except Exception:
            pass
        return [_fallback_embed(t, _VEC_DIM) for t in texts], "hash_fallback"

    def _rebuild_indexes_locked(self) -> dict[str, Any]:
        errors: list[str] = []
        fts_ok = True
        try:
            self.table.create_index(
                "text",
                config=lancedb.index.FTS(base_tokenizer="ngram", ngram_min_length=2, ngram_max_length=3),
                replace=True,
            )
        except Exception as exc:
            fts_ok = False
            errors.append(f"fts: {type(exc).__name__}: {exc}")
        for col in ("url", "embedder"):
            try:
                self.table.create_index(col, config=lancedb.index.BTree(), replace=True)
            except Exception as exc:
                errors.append(f"btree({col}): {type(exc).__name__}: {exc}")
        if not errors:
            self._dirty_writes = 0
        return {"ok": len(errors) == 0, "fts_ok": fts_ok, "errors": errors}

    def rebuild_indexes(self) -> dict[str, Any]:
        """Build native LanceDB Tantivy CJK n-gram FTS index and BTree scalar indexes on `url`/`embedder`."""
        with self._lock, file_lock(self.db_dir / ".wsc_memory.lock", timeout=15.0):
            return self._rebuild_indexes_locked()

    rebuild_fts = rebuild_indexes

    def optimize(self) -> dict[str, Any]:
        with self._lock, file_lock(self.db_dir / ".wsc_memory.lock", timeout=15.0):
            try:
                self.table.optimize()
                return {"ok": True, "backend": "lancedb", "passages": self.table.count_rows()}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

    def ingest(self, *, url: str, title: str = "", markdown: str = "", build_fts: bool = True) -> dict[str, Any]:
        if not is_module_enabled("memory_lancedb"):
            return {"ok": False, "error": "detached: memory_lancedb disabled", "chunks": 0}
        chunks = _chunk_text(markdown)
        if not chunks:
            return {"ok": True, "chunks": 0, "embedder": "none"}
        prefixed = [f"[{title}] {c}" if title else c for c in chunks]
        vecs, embedder = self._embed(prefixed, is_query=False)
        now = time.time()
        rows = [
            {
                "id": hashlib.sha256(f"{url}#{idx}".encode("utf-8")).hexdigest()[:24],
                "url": url,
                "title": title,
                "text": chunk,
                "embedder": embedder,
                "ts": now,
                "vector": vec,
            }
            for idx, (chunk, vec) in enumerate(zip(chunks, vecs))
        ]
        idx_res: dict[str, Any] | None = None
        with self._lock, file_lock(self.db_dir / ".wsc_memory.lock", timeout=15.0):
            if hasattr(self.table, "merge_insert"):
                (
                    self.table.merge_insert("id")
                    .when_matched_update_all()
                    .when_not_matched_insert_all()
                    .when_not_matched_by_source_delete(f"url = {_sql_quote(url)}")
                    .execute(rows)
                )
            else:
                self.table.delete(f"url = {_sql_quote(url)}")
                self.table.add(rows)
            self._dirty_writes += 1
            if build_fts:
                idx_res = self._rebuild_indexes_locked()
        out: dict[str, Any] = {"ok": True, "chunks": len(rows), "embedder": embedder, "backend": "lancedb"}
        if idx_res is not None and not idx_res.get("ok"):
            out["indexes_degraded"] = True
            out["index_errors"] = idx_res.get("errors", [])
        return out

    def search(self, query: str, *, limit: int = 8, rerank: bool = True, url_prefix: str = "") -> dict[str, Any]:
        if not is_module_enabled("memory_lancedb"):
            return {"ok": False, "error": "detached: memory_lancedb disabled", "results": []}
        if self.table.count_rows() == 0:
            return {"ok": True, "backend": "lancedb", "results": []}

        qvecs, embedder = self._embed([query], is_query=True)
        qvec = qvecs[0]
        k = max(1, min(int(limit), 50))
        fetch_k = max(20, min(k * 4, 60))

        # Safe prefix filter without LIKE wildcard injection (`%` / `_` treated literally via starts_with + Python check).
        prefix_sql = f"starts_with(url, {_sql_quote(url_prefix)})" if url_prefix else ""
        emb_where = f"embedder = {_sql_quote(embedder)}"
        hybrid_where = f"{emb_where} AND {prefix_sql}" if prefix_sql else emb_where

        fusion_mode = "lancedb_native_hybrid_rrf"
        hybrid_rows: list[dict[str, Any]] = []
        try:
            hybrid_rows = (
                self.table.search(query_type="hybrid", vector_column_name="vector", fts_columns="text")
                .vector(qvec)
                .text(query)
                .where(hybrid_where, prefilter=True)
                .rerank(RRFReranker(K=30))
                .limit(fetch_k)
                .to_list()
            )
        except Exception:
            hybrid_rows = []

        # Always run cross-embedder FTS complement so rows indexed under another embedder space are NEVER hidden!
        fts_rows: list[dict[str, Any]] = []
        try:
            q_fts = self.table.search(query, query_type="fts", fts_columns="text")
            if prefix_sql:
                q_fts = q_fts.where(prefix_sql, prefilter=True)
            fts_rows = q_fts.limit(fetch_k).to_list()
        except Exception:
            fts_rows = []

        # Fuse hybrid + cross-embedder FTS via Reciprocal Rank Fusion BEFORE slicing to `k` so cross-embedder exact matches are never hidden.
        rrf_scores: dict[str, float] = {}
        row_by_id: dict[str, dict[str, Any]] = {}
        for rank_list in (hybrid_rows, fts_rows):
            for pos, row in enumerate(rank_list, 1):
                rid = str(row.get("id") or "")
                if not rid:
                    continue
                if url_prefix and not str(row.get("url") or "").startswith(url_prefix):
                    continue
                rrf_scores[rid] = rrf_scores.get(rid, 0.0) + 1.0 / (30.0 + pos)
                if rid not in row_by_id:
                    row_by_id[rid] = dict(row)
        ordered: list[dict[str, Any]] = []
        for rid, score in sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True):
            item = row_by_id[rid]
            if "_relevance_score" not in item and "_score" not in item:
                item["_relevance_score"] = score
            elif hybrid_rows and fts_rows:
                item["_relevance_score"] = score
            ordered.append(item)

        if not hybrid_rows and fts_rows:
            fusion_mode = "lancedb_fts_fallback"
        elif not ordered:
            # Pure vector fallback if FTS index has not been built yet (e.g. after ingest(build_fts=False))
            try:
                v_rows = self.table.search(qvec, vector_column_name="vector").where(hybrid_where, prefilter=True).limit(fetch_k).to_list()
                for row in v_rows:
                    if not url_prefix or str(row.get("url") or "").startswith(url_prefix):
                        ordered.append(row)
                if ordered:
                    fusion_mode = "lancedb_vector_fallback"
            except Exception:
                pass

        reranker_used = fusion_mode
        if rerank and len(ordered) > 1:
            try:
                rr = get_sidecar("rerank", timeout=20.0)
                if rr is not None:
                    docs = [f"{r.get('title', '')}. {r.get('text', '')}".strip() for r in ordered]
                    ranked = rr.rerank(query, docs, top_n=k)
                    if ranked:
                        ordered = [{**ordered[r["index"]], "_rerank_score": round(r["score"], 6)} for r in ranked]
                        reranker_used = "rtx_vulkan:Qwen3-Reranker-0.6B"
            except Exception:
                pass

        results = [
            {
                "id": r["id"],
                "url": r["url"],
                "title": r["title"],
                "text": r["text"],
                "embedder": r.get("embedder", ""),
                "score": round(float(r.get("_rerank_score", r.get("_relevance_score", r.get("_score", 0.0)))), 6),
            }
            for r in ordered[:k]
        ]
        return {"ok": True, "backend": "lancedb", "embedder": embedder, "reranker": reranker_used, "results": results}

    def stats(self) -> dict[str, Any]:
        return {"backend": "lancedb", "version": lancedb.__version__, "db_dir": str(self.db_dir), "passages": self.table.count_rows(), "vec_dim": _VEC_DIM}
