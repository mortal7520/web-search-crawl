"""Convex Combination multi-list fusion and local CPU ONNX (FlashRank) / BM25 reranker."""

from __future__ import annotations

import math
import os
import re
import threading
from pathlib import Path
from typing import Any

from .dedup import canonical_url_key, domain_authority_score

_FLASHRANK_LOCK = threading.Lock()
_FLASHRANK_INSTANCES: dict[str, Any] = {}


def _tokenize(text: str) -> list[str]:
    low = (text or "").lower()
    words = re.findall(r"[a-z0-9_]{2,}", low)
    cjk = [ch for ch in low if "\u4e00" <= ch <= "\u9fff"]
    bigrams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)] if len(cjk) >= 2 else cjk
    return words + bigrams


def bm25_scores(query: str, items: list[dict[str, Any]]) -> list[float]:
    """Compute CJK-aware BM25 relevance scores aligned to `items`."""
    if not items:
        return []
    q_toks = list(dict.fromkeys(_tokenize(query)))
    if not q_toks:
        return [0.0] * len(items)

    docs = [
        _tokenize(f"{it.get('title', '')} {it.get('title', '')} {it.get('snippet', '') or it.get('text', '') or it.get('body', '')}")
        for it in items
    ]
    df = {t: 0 for t in q_toks}
    for dt in docs:
        tset = set(dt)
        for t in q_toks:
            if t in tset:
                df[t] += 1
    n_docs = len(docs)
    avgdl = max(1.0, sum(len(dt) for dt in docs) / n_docs)
    k1, b_param = 1.2, 0.75
    scores: list[float] = []
    for dt in docs:
        dl = len(dt)
        sc = 0.0
        for t in q_toks:
            tf = dt.count(t)
            if tf == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[t] + 0.5) / (df[t] + 0.5))
            sc += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b_param + b_param * (dl / avgdl)))
        scores.append(sc)
    return scores


def _minmax(vals: list[float]) -> list[float]:
    if not vals:
        return []
    lo, hi = min(vals), max(vals)
    if hi - lo <= 1e-12:
        return [1.0 if hi > 0 else 0.0 for _ in vals]
    return [(v - lo) / (hi - lo) for v in vals]


def convex_fuse(
    ranked_lists: dict[str, list[dict[str, Any]]],
    *,
    query: str = "",
    alpha: float = 0.65,
    weights: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Fuse heterogeneous ranked lists via calibrated Convex Combination rather than raw RRF.

    Score(d) = alpha * normalized_rank_list_signal(d) + (1 - alpha) * normalized_lexical_bm25(d) + 0.08 * domain_prior(d)
    """
    if not ranked_lists:
        return []
    eff_alpha = max(0.0, min(1.0, float(alpha)))
    w_map = weights or {}
    catalog: dict[str, dict[str, Any]] = {}
    raw_list_scores: dict[str, float] = {}

    for src_name, rows in ranked_lists.items():
        if not rows:
            continue
        src_w = float(w_map.get(src_name, 1.0))
        n = len(rows)
        local_vals = []
        for idx, row in enumerate(rows):
            # Preserve explicit upstream continuous score if provided, else smooth inverse-rank prior
            if isinstance(row.get("score"), (int, float)):
                local_vals.append(float(row["score"]))
            else:
                local_vals.append((n - idx) / max(1.0, float(n)))
        norm_vals = _minmax(local_vals)

        for idx, (row, nval) in enumerate(zip(rows, norm_vals), start=1):
            url = str(row.get("url") or row.get("html_url") or "").strip()
            doi = str(row.get("DOI") or "").strip().lower()
            ident = f"doi:{doi}" if doi else canonical_url_key(url) or f"{src_name}:{idx}"
            if ident not in catalog:
                entry = dict(row)
                entry["sources"] = [src_name]
                entry["ranks_by_source"] = {src_name: idx}
                catalog[ident] = entry
            else:
                entry = catalog[ident]
                if src_name not in entry["sources"]:
                    entry["sources"].append(src_name)
                    entry["ranks_by_source"][src_name] = idx
                if len(str(row.get("snippet") or "")) > len(str(entry.get("snippet") or "")):
                    entry["snippet"] = row.get("snippet")
            raw_list_scores[ident] = raw_list_scores.get(ident, 0.0) + src_w * nval

    keys = list(catalog.keys())
    if not keys:
        return []
    list_norm = _minmax([raw_list_scores[k] for k in keys])
    lex_norm = _minmax(bm25_scores(query, [catalog[k] for k in keys])) if query.strip() else [0.0] * len(keys)

    fused: list[dict[str, Any]] = []
    for k, ls, bm in zip(keys, list_norm, lex_norm):
        item = dict(catalog[k])
        prior = domain_authority_score(str(item.get("url") or ""))
        if query.strip():
            score = eff_alpha * ls + (1.0 - eff_alpha) * bm + 0.08 * prior
        else:
            score = ls + 0.08 * prior
        item["fusion_score"] = round(score, 6)
        item["fusion_method"] = "convex_combination"
        fused.append(item)

    fused.sort(key=lambda x: (-float(x["fusion_score"]), str(x.get("url") or "")))
    return fused


def _resolve_flashrank_cache(cache_dir: str | Path | None = None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    app_root = os.environ.get("WSC_APP_ROOT", r"D:\Apps\WebSearchCrawl")
    return Path(app_root) / "cache" / "flashrank"


def _get_flashrank_ranker(model_name: str, cache_dir: Path) -> Any | None:
    model_dir = cache_dir / model_name
    allow_dl = os.environ.get("WSC_FLASHRANK_ALLOW_DOWNLOAD") in {"1", "true", "yes"}
    if not model_dir.exists() and (os.environ.get("PYTEST_CURRENT_TEST") or not allow_dl):
        return None
    cache_key = f"{cache_dir}:{model_name}"
    with _FLASHRANK_LOCK:
        if cache_key in _FLASHRANK_INSTANCES:
            return _FLASHRANK_INSTANCES[cache_key]
        from flashrank import Ranker

        cache_dir.mkdir(parents=True, exist_ok=True)
        ranker = Ranker(model_name=model_name, cache_dir=str(cache_dir), log_level="WARNING")
        _FLASHRANK_INSTANCES[cache_key] = ranker
        return ranker


def rerank_items(
    query: str,
    items: list[dict[str, Any]],
    *,
    backend: str = "auto",
    model_name: str = "ms-marco-MiniLM-L-12-v2",
    cache_dir: str | Path | None = None,
    top_k: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Rerank items using FlashRank ONNX (when model ready) or CJK BM25 + authority fallback."""
    if not items:
        return [], {"reranker": "none", "count": 0}
    if not str(query or "").strip():
        out = [dict(x) for x in items]
        return (out[:top_k] if top_k else out), {"reranker": "passthrough", "count": len(out)}

    eff_cache = _resolve_flashrank_cache(cache_dir)
    used_backend = "bm25_authority"
    reranked_rows: list[dict[str, Any]] | None = None

    # 1. Optional local RTX 5070 Ti Vulkan llama.cpp /v1/rerank (Qwen3-Reranker-0.6B Apache-2.0)
    llama_rerank_url = os.environ.get("WSC_LLAMA_RERANK_URL")
    if backend in {"auto", "llama", "vulkan"} and llama_rerank_url and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from gpu.llama_sidecar import LlamaSidecarClient

            docs = [
                f"{it.get('title', '')}. {it.get('snippet') or it.get('text') or it.get('body') or ''}".strip()
                for it in items
            ]
            ranked = LlamaSidecarClient(base_url=llama_rerank_url, timeout=12.0).rerank(query, docs)
            if ranked:
                by_id = {int(r["index"]): float(r["score"]) for r in ranked}
                scored = []
                for idx, it in enumerate(items):
                    row = dict(it)
                    sc = by_id.get(idx, 0.0) + 0.05 * domain_authority_score(str(it.get("url") or ""))
                    row["rerank_score"] = round(sc, 6)
                    scored.append((idx, sc, row))
                scored.sort(key=lambda t: (-t[1], t[0]))
                reranked_rows = [t[2] for t in scored]
                used_backend = "llama_vulkan:Qwen3-Reranker-0.6B"
        except Exception:
            reranked_rows = None

    if reranked_rows is None and backend in {"auto", "flashrank"}:
        try:
            ranker = _get_flashrank_ranker(model_name, eff_cache)
            if ranker is not None:
                from flashrank import RerankRequest

                passages = [
                    {
                        "id": idx,
                        "text": f"{it.get('title', '')}. {it.get('snippet') or it.get('text') or it.get('body') or ''}".strip(),
                    }
                    for idx, it in enumerate(items)
                ]
                res = ranker.rerank(RerankRequest(query=query, passages=passages))
                by_id = {int(r["id"]): float(r.get("score", 0.0)) for r in res}
                # Normalize and blend lightly with domain authority prior
                raw_scores = [by_id.get(i, 0.0) for i in range(len(items))]
                scored = []
                for idx, it in enumerate(items):
                    row = dict(it)
                    sc = raw_scores[idx] + 0.05 * domain_authority_score(str(it.get("url") or ""))
                    row["rerank_score"] = round(sc, 6)
                    scored.append((idx, sc, row))
                scored.sort(key=lambda t: (-t[1], t[0]))
                reranked_rows = [t[2] for t in scored]
                used_backend = f"flashrank:{model_name}"
        except Exception:
            reranked_rows = None

    if reranked_rows is None:
        bm = _minmax(bm25_scores(query, items))
        scored = []
        for idx, (it, b_sc) in enumerate(zip(items, bm)):
            row = dict(it)
            base_fusion = float(it.get("fusion_score") or 0.0)
            prior = domain_authority_score(str(it.get("url") or ""))
            sc = 0.65 * b_sc + 0.25 * base_fusion + 0.10 * prior
            row["rerank_score"] = round(sc, 6)
            scored.append((idx, sc, row))
        scored.sort(key=lambda t: (-t[1], t[0]))
        reranked_rows = [t[2] for t in scored]
        used_backend = "bm25_authority" if backend in {"auto", "bm25", "flashrank"} else f"{backend}_fallback_bm25"

    if top_k is not None and top_k > 0:
        reranked_rows = reranked_rows[: int(top_k)]
    return reranked_rows, {"reranker": used_backend, "count": len(reranked_rows)}
