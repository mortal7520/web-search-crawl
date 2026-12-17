"""L3 true Per-Source RRF fusion, Rust `rensa` CJK 2-gram deduplication, and RTX 5070 Ti `Qwen3-Reranker` / `FlashRank` ONNX (D:-resident cache)."""

from __future__ import annotations

import os
import re
import threading
import urllib.parse
from typing import Any

from wsc.gpu import get_sidecar
from wsc.kernel.config import FLASHRANK_CACHE_DIR
from wsc.search.providers import repository_matches

_FLASHRANK_LOCK = threading.Lock()
_FLASHRANK_RANKER: Any = None


def _tokenize_for_rensa(text: str) -> list[str]:
    low = (text or "").lower()
    toks = re.findall(r"[a-z0-9_]{2,}", low)
    cjk = [c for c in low if "\u4e00" <= c <= "\u9fff"]
    toks.extend(cjk[i] + cjk[i + 1] for i in range(max(0, len(cjk) - 1)))
    return toks or cjk


def candidate_key(raw: str) -> str:
    """Lowercase scheme and host only; preserve case-sensitive path and query (e.g., YouTube/shortlink IDs)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        sp = urllib.parse.urlsplit(s)
        if not sp.scheme or not sp.netloc:
            return s.rstrip("/")
        path = sp.path or "/"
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
            u = candidate_key(str(r.get("url") or ""))
            if not u or u in seen_in_src:
                continue
            seen_in_src.add(u)
            rrf[u] = rrf.get(u, 0.0) + 1.0 / (k + local_rank)
            sources_by_url.setdefault(u, [])
            if src not in sources_by_url[u]:
                sources_by_url[u].append(src)
            if u not in by_url or len(str(r.get("snippet") or "")) > len(str(by_url[u].get("snippet") or "")):
                by_url[u] = dict(r)
                by_url[u].pop("also_seen_at", None)  # Only local fusion may supply alternatives.

    uniq: list[dict[str, Any]] = []
    for u, item in sorted(by_url.items(), key=lambda kv: rrf.get(kv[0], 0.0), reverse=True):
        item["rrf_score"] = round(rrf.get(u, 0.0), 6)
        item.pop("sources", None)
        if len(sources_by_url.get(u, [])) > 1:
            item["sources"] = sources_by_url[u]
        uniq.append(item)

    if len(uniq) < 2:
        return uniq
    try:
        from rensa import RMinHash, RMinHashLSH

        lsh = RMinHashLSH(threshold=0.8, num_perm=64, num_bands=16)
        kept: list[dict[str, Any]] = []
        # Shared boilerplate can dominate the fingerprint, especially when
        # titles use scripts outside the tokenizer. Require title agreement.
        titles = [" ".join(str(row.get("title") or "").split()) for row in uniq]
        snippets = [" ".join(str(row.get("snippet") or "").split()) for row in uniq]
        urls = [urllib.parse.urlsplit(candidate_key(row["url"])) for row in uniq]
        # Tracking tags may vary between copies. Never reorder, decode or
        # case-fold other parameters, or replace the URL used to read a page.
        params = [tuple(p for p in u.query.split("&") if p and not p.startswith("utm_")) for u in urls]
        for idx, r in enumerate(uniq):
            mh = RMinHash(num_perm=64, seed=42)
            toks = _tokenize_for_rensa(f"{r.get('title', '')} {r.get('snippet', '')}")
            if toks and titles[idx]:
                mh.update(toks)
                duplicate = None
                for j in lsh.query(mh):
                    if titles[j] != titles[idx] or snippets[j] != snippets[idx]:
                        continue
                    a, b = urls[idx], urls[j]
                    if params[idx] != params[j] or (a.path != b.path and a.path.rstrip("/") == b.path.rstrip("/")):
                        continue
                    if len(snippets[idx]) < 16:
                        # Weak title-only matches can share a display slot
                        # only when the same engines returned both paths
                        # on one origin. Preserve every parameterized URL.
                        if not r.get("sources") or r["sources"] != uniq[j].get("sources"):
                            continue
                        if a.query or b.query or (a.scheme, a.netloc) != (b.scheme, b.netloc):
                            continue
                    duplicate = j
                    break
                if duplicate is not None:
                    # RRF votes belong to the exact URL. A shared snippet
                    # must not let a mirror vote for a different page.
                    uniq[duplicate].setdefault("also_seen_at", []).append(r["url"])
                else:
                    lsh.insert(idx, mh)
                    kept.append(r)
            else:
                kept.append(r)
        return kept
    except Exception:
        for row in uniq:
            row.pop("also_seen_at", None)
        return uniq


def requested_title(query: str) -> str:
    title = " ".join(query.split())
    if title.startswith('"') and title.endswith('"'):
        return title[1:-1].strip()
    return title


def preserve_title(query: str, candidates: list[dict[str, Any]], ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one exact title when repeated engine votes crowd it out. Never replace the top hit."""
    if len(ranked) < 2:
        return ranked
    # Do not displace the only lead from a different set of providers.
    votes = ranked[-1].get("sources") or []
    if len(votes) < 2 or not any(r.get("sources") == votes for r in ranked[:-1]):
        return ranked
    title = requested_title(query)

    def matches(row: dict[str, Any]) -> bool:
        return " ".join(str(row.get("title") or "").split()) == title

    if not title or any(map(matches, ranked)):
        return ranked
    exact = next(filter(matches, candidates), None)
    if not exact:
        return ranked
    return [*ranked[:-1], {**exact, "selection_reason": "exact_title"}]


def keep_identity(query, name, candidates, ranked, supplements, first_urls):
    """One precise lead after the primary hit. A matching name never certifies an owner."""
    if len(ranked) < 2 or ranked[-1].get("selection_reason") == "exact_title":
        return ranked

    def key(text):
        return " ".join(re.findall(r"\w+", text.casefold()))

    title = key(query)

    def on_topic(row):
        headline = key(str(row.get("title") or ""))
        return headline == title or headline.startswith(title + " ")

    if not title or any(map(on_topic, ranked[:2])):
        return ranked
    # Require a provider's first result or repeated routes, not just
    # a string in a snippet. These votes never count as citations.
    hit = next((r for r in candidates if (len(r.get("sources", ())) >= 2 or r["url"] in first_urls)
                and str(r.get("title") or "").partition(" - ")[0].strip() == query), None)
    reason = "title_match"
    if not hit and name:
        # Keep project documentation ahead of a repository by the same name.
        if any(name.casefold() in (urllib.parse.urlsplit(r["url"]).hostname or "").split(".") for r in ranked[:2]):
            return ranked
        # Only root repository identities have these alias semantics.
        def project_id(row):
            return row["url"].rstrip("/").casefold() if repository_matches(row["url"], name) else None

        choices = {project_id(r): r for r in [*supplements, *candidates] if project_id(r) and not r.get("is_fork")}
        if len(choices) == 1:
            if any(project_id(r) in choices for r in ranked[:2]):
                return ranked
            hit = next((r for r in ranked if project_id(r) in choices), next(iter(choices.values())))
            ranked = [r for r in ranked if project_id(r) not in choices or r is hit]
            reason = "project_name"
    if not hit or any(row["url"] == hit["url"] for row in ranked[:2]):
        return ranked
    lead = next((r for r in ranked if r["url"] == hit["url"]), hit)
    rest = [r for r in ranked[1:] if r["url"] != hit["url"]]
    return [ranked[0], {**lead, "selection_reason": reason}, *rest[:len(ranked)-2]]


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
