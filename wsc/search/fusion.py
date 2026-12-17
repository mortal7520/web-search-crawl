"""L3 true Per-Source RRF fusion, Rust `rensa` CJK 2-gram deduplication, and RTX 5070 Ti `Qwen3-Reranker` / `FlashRank` ONNX (D:-resident cache)."""

from __future__ import annotations

import os
import re
import threading
import urllib.parse
from typing import Any

from wsc.gpu import get_sidecar
from wsc.kernel.config import FLASHRANK_CACHE_DIR

_FLASHRANK_LOCK = threading.Lock()
_FLASHRANK_RANKER: Any = None


def _tokenize_for_rensa(text: str) -> list[str]:
    low = (text or "").lower()
    toks = re.findall(r"[a-z0-9_]{2,}", low)
    cjk = [c for c in low if "\u4e00" <= c <= "\u9fff"]
    toks.extend(cjk[i] + cjk[i + 1] for i in range(max(0, len(cjk) - 1)))
    return toks or cjk


def _canon_url(raw: str) -> str:
    """Lowercase scheme and host only; preserve case-sensitive path and query (e.g., YouTube/shortlink IDs)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        sp = urllib.parse.urlsplit(s)
        if not sp.scheme or not sp.netloc:
            return s.rstrip("/")
        path = sp.path.rstrip("/") or "/"
        return urllib.parse.urlunsplit((sp.scheme.lower(), sp.netloc.lower(), path, sp.query, ""))
    except ValueError:
        return s.rstrip("/")


def fuse_and_deduplicate(rows_or_lists: list[dict[str, Any]] | dict[str, list[dict[str, Any]]], *, k: float = 30.0) -> list[dict[str, Any]]:
    """True Per-Source RRF fusion (every engine's #1 gets equal `1/(k+1)` weight!) followed by Rust `rensa.RMinHashLSH` dedup."""
    if isinstance(rows_or_lists, dict):
        grouped = rows_or_lists
    else:
        grouped = {}
        for r in rows_or_lists:
            src = str(r.get("source") or "default")
            grouped.setdefault(src, []).append(r)

    by_url: dict[str, dict[str, Any]] = {}
    rrf: dict[str, float] = {}
    sources_by_url: dict[str, list[str]] = {}
    for src, items in grouped.items():
        seen_in_src: set[str] = set()
        for local_rank, r in enumerate(items, 1):
            u = _canon_url(str(r.get("url") or ""))
            if not u or u in seen_in_src:
                continue
            seen_in_src.add(u)
            rrf[u] = rrf.get(u, 0.0) + 1.0 / (k + local_rank)
            sources_by_url.setdefault(u, [])
            if src not in sources_by_url[u]:
                sources_by_url[u].append(src)
            if u not in by_url or len(str(r.get("snippet") or "")) > len(str(by_url[u].get("snippet") or "")):
                by_url[u] = dict(r)

    uniq: list[dict[str, Any]] = []
    for u, item in sorted(by_url.items(), key=lambda kv: rrf.get(kv[0], 0.0), reverse=True):
        item["rrf_score"] = round(rrf.get(u, 0.0), 6)
        if len(sources_by_url.get(u, [])) > 1:
            item["sources"] = sources_by_url[u]
        uniq.append(item)

    if len(uniq) <= 2:
        return uniq
    try:
        from rensa import RMinHash, RMinHashLSH

        lsh = RMinHashLSH(threshold=0.8, num_perm=64, num_bands=16)
        kept: list[dict[str, Any]] = []
        # Shared boilerplate can dominate the fingerprint, especially when
        # titles use scripts outside the tokenizer. Require title agreement.
        titles = [" ".join(str(row.get("title") or "").split()) for row in uniq]
        for idx, r in enumerate(uniq):
            mh = RMinHash(num_perm=64, seed=42)
            toks = _tokenize_for_rensa(f"{r.get('title', '')} {r.get('snippet', '')}")
            if toks:
                mh.update(toks)
                if not titles[idx] or not any(titles[j] == titles[idx] for j in lsh.query(mh)):
                    lsh.insert(idx, mh)
                    kept.append(r)
            else:
                kept.append(r)
        return kept
    except Exception:
        return uniq


def _get_flashrank() -> Any:
    global _FLASHRANK_RANKER
    with _FLASHRANK_LOCK:
        if _FLASHRANK_RANKER is None:
            from flashrank import Ranker

            FLASHRANK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            _FLASHRANK_RANKER = Ranker(cache_dir=str(FLASHRANK_CACHE_DIR), log_level="WARNING")
        return _FLASHRANK_RANKER


def rerank(query: str, rows: list[dict[str, Any]], *, top_k: int = 10) -> tuple[list[dict[str, Any]], str]:
    """Rerank via local RTX 5070 Ti `Qwen3-Reranker-0.6B`, falling back to D:-cached `FlashRank` ONNX or passthrough."""
    if len(rows) <= 1:
        return rows[:top_k], "passthrough"
    docs = [f"{r.get('title', '')}. {r.get('snippet', '')}".strip() for r in rows]

    try:
        sc = get_sidecar("rerank", timeout=20.0)
        if sc is not None:
            ranked = sc.rerank(query, docs, top_n=top_k)
            if ranked:
                out = [{**rows[r["index"]], "score": round(r["score"], 6)} for r in ranked]
                return out, "rtx_vulkan:Qwen3-Reranker-0.6B"
    except Exception:
        pass

    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from flashrank import RerankRequest

            ranker = _get_flashrank()
            passages = [{"id": i, "text": d} for i, d in enumerate(docs)]
            res = ranker.rerank(RerankRequest(query=query, passages=passages))
            out = [{**rows[int(x["id"])], "score": round(float(x["score"]), 6)} for x in res[:top_k]]
            return out, "flashrank_onnx"
        except Exception:
            pass

    return rows[:top_k], "passthrough"
