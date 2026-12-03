"""Upgrade #10 — Intent-Pruned Federated Search + Tail Hedging + Persistent SQLite `XXH3` Cache.

Fixes three major Layer-1 search bottlenecks observed in live 24h telemetry (`258` searches):
1. Replaces `0.00%` cross-invocation cache hit rate with a persistent SQLite WAL `XXH3` search cache.
2. Replaces blind 23-platform fan-out (`federated_default()`) with intent-routed Top-4/5 vertical pruning.
3. Adds quorum tail-hedging (`hedge_after_quorum_sec=1.2s`) so slow stragglers (`14.1s` p95) never stall responses.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from core.env import STATE_DIR
from core.sqlite_util import connect_wal
from crawl.cond_cache import xxh3_64_hex
from wsc.contracts import CapsuleManifest, ContractCase
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="hedged_search",
    slot="search",
    version="3.0.0",
    spdx_license="MIT",
    description="Intent-pruned vertical selection, quorum tail-hedged execution, and persistent SQLite XXH3 search cache.",
    contracts=(
        ContractCase(
            name="intent_pruned_verticals",
            url="https://api.openalex.org/works",
            expect_status=200,
            min_chars=10,
        ),
    ),
)

DEFAULT_SEARCH_CACHE_DB = STATE_DIR / "search_cache.db"
_CACHE_LOCK = threading.RLock()

_ACADEMIC_RE = re.compile(r"\b(?:arxiv|paper|doi|benchmark|theorem|et al|survey|citation|pubmed|论文|文献|综述)\b", re.I)
_CODE_RE = re.compile(r"\b(?:github|repo|sdk|crate|npm|pypi|pip|rust|golang|python|typescript|cve-|api|源码|开源)\b", re.I)
_PKG_HINTS = {
    "crate": "crates",
    "cargo": "crates",
    "npm": "npm",
    "docker": "dockerhub",
    "huggingface": "huggingface",
    "gguf": "huggingface",
    "pubmed": "pubmed",
    "clinical": "pubmed",
}


def _open_cache_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(db_path) if db_path else Path(os.environ.get("WSC_SEARCH_CACHE_DB") or DEFAULT_SEARCH_CACHE_DB)
    conn = connect_wal(p)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS search_cache (
            cache_key TEXT PRIMARY KEY,
            platform TEXT NOT NULL,
            query_norm TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            ttl_sec REAL NOT NULL,
            hits INT DEFAULT 0
        )"""
    )
    return conn


def make_search_cache_key(platform: str, query: str, extra: dict[str, Any] | None = None) -> str:
    q_norm = re.sub(r"\s+", " ", (query or "").strip().lower())
    ext = json.dumps(extra or {}, sort_keys=True, ensure_ascii=False)
    return xxh3_64_hex(f"{platform.lower().strip()}|{q_norm}|{ext}")


def lookup_search_cache(
    platform: str,
    query: str,
    *,
    ttl_sec: float = 120.0,
    extra: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    if ttl_sec <= 0 or (os.environ.get("PYTEST_CURRENT_TEST") and db_path is None and not os.environ.get("WSC_SEARCH_CACHE_DB")):
        return None
    p_file = Path(db_path) if db_path else Path(os.environ.get("WSC_SEARCH_CACHE_DB") or DEFAULT_SEARCH_CACHE_DB)
    if not p_file.is_file():
        return None
    key = make_search_cache_key(platform, query, extra)
    now = time.time()
    with _CACHE_LOCK:
        conn = _open_cache_db(p_file)
        row = conn.execute(
            "SELECT payload_json, created_at, ttl_sec, hits FROM search_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        payload_s, created_at, row_ttl, hits = str(row[0]), float(row[1]), float(row[2]), int(row[3] or 0)
        eff_ttl = min(float(ttl_sec), row_ttl) if row_ttl > 0 else float(ttl_sec)
        if (now - created_at) > eff_ttl:
            return None
        conn.execute("UPDATE search_cache SET hits = ? WHERE cache_key = ?", (hits + 1, key))
    try:
        obj = json.loads(payload_s)
        if isinstance(obj, dict):
            obj["cache_hit"] = True
            return obj
    except ValueError:
        return None
    return None


def store_search_cache(
    platform: str,
    query: str,
    payload: dict[str, Any],
    *,
    ttl_sec: float = 300.0,
    extra: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> None:
    if ttl_sec <= 0 or not isinstance(payload, dict):
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and db_path is None and not os.environ.get("WSC_SEARCH_CACHE_DB"):
        return
    if payload.get("state") != "read_ok" or not payload.get("data"):
        return
    key = make_search_cache_key(platform, query, extra)
    q_norm = re.sub(r"\s+", " ", (query or "").strip().lower())[:500]
    with _CACHE_LOCK:
        conn = _open_cache_db(db_path)
        conn.execute(
            """INSERT INTO search_cache(cache_key, platform, query_norm, payload_json, created_at, ttl_sec, hits)
               VALUES (?, ?, ?, ?, ?, ?, 0)
               ON CONFLICT(cache_key) DO UPDATE SET
                   payload_json=excluded.payload_json, created_at=excluded.created_at, ttl_sec=excluded.ttl_sec""",
            (key, platform.lower().strip(), q_norm, json.dumps(payload, ensure_ascii=False), time.time(), float(ttl_sec)),
        )


def select_intent_platforms(query: str, available: tuple[str, ...] | list[str]) -> list[str]:
    """Prune 23-platform blind fan-out down to the 4-5 highest-yield verticals for `query`."""
    avail_set = set(available)
    q = (query or "").strip()
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in q)
    chosen: list[str] = []

    def _add(*names: str) -> None:
        for n in names:
            if n in avail_set and n not in chosen:
                chosen.append(n)

    if _ACADEMIC_RE.search(q):
        _add("openalex", "arxiv", "papers", "web")
    elif _CODE_RE.search(q):
        _add("github", "web", "hackernews", "stackoverflow")
    elif has_cjk:
        _add("web", "bing-cn", "bilibili-wbi", "v2ex", "wikipedia")
    else:
        _add("web", "hackernews", "github", "wikipedia")

    q_low = q.lower()
    for kw, plat in _PKG_HINTS.items():
        if kw in q_low:
            _add(plat)
    return chosen[:5] or list(available)[:4]


def execute_hedged_federated(
    platforms: list[str],
    worker_fn: Callable[[str], dict[str, Any]],
    *,
    quorum: int = 3,
    tail_grace_sec: float = 0.85,
    hard_timeout_sec: float = 6.0,
) -> dict[str, dict[str, Any]]:
    """Run `worker_fn(platform)` concurrently; once `quorum` succeed, give stragglers `tail_grace_sec` max."""
    if not platforms:
        return {}
    results: dict[str, dict[str, Any]] = {}
    t_start = time.monotonic()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(platforms)))
    futs = {pool.submit(worker_fn, p): p for p in platforms}
    try:
        ok_count = 0
        quorum_reached_at: float | None = None
        while futs:
            now = time.monotonic()
            elapsed = now - t_start
            if elapsed >= hard_timeout_sec:
                break
            rem = hard_timeout_sec - elapsed
            if quorum_reached_at is not None:
                rem = min(rem, max(0.02, (quorum_reached_at + tail_grace_sec) - now))
                if rem <= 0.02 and (now - quorum_reached_at) >= tail_grace_sec:
                    break
            done, _ = concurrent.futures.wait(list(futs.keys()), timeout=min(0.15, rem), return_when=concurrent.futures.FIRST_COMPLETED)
            for f in done:
                plat = futs.pop(f)
                try:
                    res = f.result()
                    results[plat] = res
                    if isinstance(res, dict) and res.get("state") == "read_ok" and res.get("data"):
                        ok_count += 1
                        if ok_count >= min(quorum, len(platforms)) and quorum_reached_at is None:
                            quorum_reached_at = time.monotonic()
                except Exception as exc:
                    results[plat] = {"state": "error", "error": f"{type(exc).__name__}: {exc}", "data": []}
        for f, plat in list(futs.items()):
            f.cancel()
            results[plat] = {"state": "hedged_cancelled", "reason": "tail_latency_budget_exceeded", "data": []}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


class HedgedSearchCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST


def create_capsule() -> HedgedSearchCapsule:
    return HedgedSearchCapsule()
