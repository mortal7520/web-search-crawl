"""Hybrid semantic + BM25 memory deeply utilizing `LanceDB` native Rust `query_type='hybrid'` + `RRFReranker` + `BTree` scalar indexes + `optimize()` + RTX 5070 Ti `Qwen3`."""

from __future__ import annotations

import hashlib
import math
import re
import time
from pathlib import Path
from typing import Any

import lancedb
from lancedb.rerankers import RRFReranker
import pyarrow as pa

from wsc.config import MEMORY_DIR, is_module_enabled
from wsc.gpu import get_sidecar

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


def _l2_slice(vec: list[float], dim: int = _VEC_DIM) -> list[float]:
    v = [float(x) for x in vec[:dim]]
    if len(v) < dim:
        v.extend([0.0] * (dim - len(v)))
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm > 1e-12 else v


def _fallback_embed(text: str, dim: int = _VEC_DIM) -> list[float]:
    """Deterministic fallback ONLY when local GPU sidecar is disabled or in offline unit tests."""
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
    """Chunk text without truncating long paragraphs (uses sliding stride with overlap)."""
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


class MemoryStore:
    """Deep LanceDB wrapper: native Tantivy CJK n-gram FTS + native `query_type='hybrid'` `RRFReranker` + `BTree` scalar indexes + `optimize()`."""

    def __init__(self, db_dir: str | Path | None = None) -> None:
        self.db_dir = Path(db_dir) if db_dir else MEMORY_DIR
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self.db = lancedb.connect(str(self.db_dir))
        if _TABLE_NAME in self.db.list_tables().tables:
            self.table = self.db.open_table(_TABLE_NAME)
        else:
            self.table = self.db.create_table(_TABLE_NAME, schema=_SCHEMA)

    def _embed(self, texts: list[str], *, is_query: bool = False) -> tuple[list[list[float]], str]:
        sc = get_sidecar("embed", timeout=20.0)
        if sc is not None:
            try:
                inputs = [f"Instruct: Retrieve relevant passages.\nQuery: {t}" if is_query else t for t in texts]
                raw = sc.embed(inputs)
                if raw and len(raw) == len(texts):
                    return [_l2_slice(v, _VEC_DIM) for v in raw], "rtx_vulkan:Qwen3-Embedding-0.6B"
            except Exception:
                pass
        return [_fallback_embed(t, _VEC_DIM) for t in texts], "hash_fallback"

    def rebuild_indexes(self) -> None:
        """Build native LanceDB Tantivy CJK n-gram FTS index and BTree scalar indexes on `url`/`embedder`."""
        try:
            self.table.create_index(
                "text",
                config=lancedb.index.FTS(base_tokenizer="ngram", ngram_min_length=2, ngram_max_length=3),
                replace=True,
            )
        except Exception:
            pass
        for col in ("url", "embedder"):
            try:
                self.table.create_index(col, config=lancedb.index.BTree(), replace=True)
            except Exception:
                pass

    rebuild_fts = rebuild_indexes

    def optimize(self) -> dict[str, Any]:
        """Run native LanceDB fragment compaction & cleanup (`table.optimize()`)."""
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
        # Delete stale orphan chunks for this URL before inserting updated chunks
        safe_url = url.replace("'", "''")
        try:
            self.table.delete(f"url = '{safe_url}'")
        except Exception:
            pass
        self.table.add(rows)
        if build_fts:
            self.rebuild_indexes()
        return {"ok": True, "chunks": len(rows), "embedder": embedder, "backend": "lancedb"}

    def search(self, query: str, *, limit: int = 8, rerank: bool = True, url_prefix: str = "") -> dict[str, Any]:
        if not is_module_enabled("memory_lancedb"):
            return {"ok": False, "error": "detached: memory_lancedb disabled", "results": []}
        if self.table.count_rows() == 0:
            return {"ok": True, "backend": "lancedb", "results": []}

        qvecs, embedder = self._embed([query], is_query=True)
        qvec = qvecs[0]
        k = max(1, min(int(limit), 50))
        fetch_k = max(20, min(k * 4, 50))
        where_parts = [f"embedder = '{embedder}'"]
        if url_prefix:
            safe_pre = url_prefix.replace("'", "''")
            where_parts.append(f"url LIKE '{safe_pre}%'")
        where_clause = " AND ".join(where_parts)

        # Native LanceDB Rust hybrid search (ANN vector + Tantivy BM25 fused via native RRFReranker)
        fusion_mode = "lancedb_native_hybrid_rrf"
        ordered: list[dict[str, Any]] = []
        try:
            ordered = (
                self.table.search(query_type="hybrid", vector_column_name="vector", fts_columns="text")
                .vector(qvec)
                .text(query)
                .where(where_clause, prefilter=True)
                .rerank(RRFReranker(K=30))
                .limit(fetch_k)
                .to_list()
            )
        except Exception:
            ordered = []

        # Fallback if table contains rows indexed under a different embedder space: run pure FTS
        if not ordered:
            fusion_mode = "lancedb_fts_fallback"
            try:
                q_fts = self.table.search(query, query_type="fts", fts_columns="text")
                if url_prefix:
                    q_fts = q_fts.where(f"url LIKE '{url_prefix.replace(chr(39), chr(39)*2)}%'", prefilter=True)
                ordered = q_fts.limit(fetch_k).to_list()
            except Exception:
                ordered = []

        reranker_used = fusion_mode
        if rerank and len(ordered) > 1:
            rr = get_sidecar("rerank", timeout=20.0)
            if rr is not None:
                try:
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
