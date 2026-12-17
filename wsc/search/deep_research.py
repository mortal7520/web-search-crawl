"""L3 federated search orchestrator (cooperative cancellation without exit hangs, persistent SQLite cache, BanditRouter) & multi-round `deep_research()` (`schema_version=1|2`)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import queue
import re
import threading
import time
import urllib.parse
from difflib import SequenceMatcher
from typing import Any

from wsc.fetch.router import fetch
from wsc.kernel.cache import get_search_cache, set_search_cache
from wsc.kernel.registry import is_module_enabled
from wsc.search.bandit import BanditRouter
from wsc.search.catalog import resolve_platform
from wsc.search.fusion import fuse_and_deduplicate, rerank
from wsc.search.providers import (
    available_tier0_providers,
    is_cjk_query,
    matches_site,
    search_arxiv,
    search_ddgs,
    search_github,
    search_mcporter,
    search_openserp,
    search_platform_cli,
    search_tailnet_searxng,
    target_sites,
)

_BANDIT = BanditRouter()
_CODE_INTENT_RE = re.compile(
    r"(?<![a-z0-9])(?:github|repo|sdk|cli|library|crate|package|rust|python|typescript|golang|npm|pypi|open[- ]?source|api|framework|lancedb|crawler)(?![a-z0-9])",
    re.I,
)
_PAPER_INTENT_RE = re.compile(
    r"(?<![a-z0-9])(?:paper|arxiv|preprint|transformer|llm|diffusion|theorem|survey|ablation|citation|neural|attention)(?![a-z0-9])|论文",
    re.I,
)


def _cache_key(q: str, plat: str, limit: int, engines: tuple[str, ...]) -> str:
    raw = f"v3|{q}|{plat}|{int(limit)}|{','.join(engines)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _in_scope(url: str, sites: tuple[str, ...]) -> bool:
    if not sites:
        return True
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme in {"http", "https"} and matches_site(parsed.hostname or "", sites)
    except ValueError:
        return False


def federated_search(
    query: str,
    *,
    platform: str = "web",
    limit: int = 10,
    engines: tuple[str, ...] = ("tier0", "ddgs", "mcporter", "exa", "openserp", "tailnet", "firstparty"),
    cache_ttl: float = 120.0,
) -> dict[str, Any]:
    """Run parallel OSS + Tier-0 search with Bandit ordering, cooperative subprocess cancellation (zero exit hang), true Per-Source RRF, Rust `rensa`, and RTX Qwen3 rerank."""
    if not is_module_enabled("search_oss"):
        return {"ok": False, "error": "detached: search_oss disabled", "results": []}
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "results": []}

    canon, meta = resolve_platform(platform)
    ckey = _cache_key(q, canon, limit, engines)
    use_disk_cache = cache_ttl > 0 and not os.environ.get("PYTEST_CURRENT_TEST")
    if use_disk_cache and (cached := get_search_cache(ckey, max_age=cache_ttl)):
        return {**cached, "cached": True}

    sites = target_sites(q)
    if canon != "web":
        dom = str(meta.get("domain") or "")
        # Native social providers can have alternate domains. A generic
        # fallback, however, must honor the domain it was asked to search.
        def scoped(rows: list[dict[str, Any]], domain: str) -> list[dict[str, Any]]:
            return [r for r in rows if _in_scope(r.get("url", ""), sites)
                    and (not domain or _in_scope(r.get("url", ""), (domain,)))]

        raw = scoped(search_platform_cli(canon, q, limit), dom if canon == "github" else "")
        if not raw:
            site_q = f"site:{dom} {q}" if dom else q
            raw = scoped(search_ddgs(site_q, limit), dom)
        deduped = fuse_and_deduplicate({canon: raw})
        ranked, rr = rerank(q, deduped, top_k=limit)
        res = {"ok": True, "query": q, "platform": canon, "reranker": rr, "count": len(ranked), "results": ranked}
        if use_disk_cache and ranked:
            set_search_cache(ckey, res, ttl=cache_ttl)
        return res

    cancel_ev = threading.Event()
    task_map: dict[str, Any] = {}
    if "tier0" in engines:
        for tname, tfn in available_tier0_providers():
            task_map[tname] = lambda _fn=tfn: _fn(q, limit)
    if "ddgs" in engines:
        task_map["ddgs"] = lambda: search_ddgs(q, limit)
    if "mcporter" in engines:
        task_map["mcporter:open-websearch"] = lambda: search_mcporter(q, limit, "open-websearch.search", cancel_event=cancel_ev)
    if "exa" in engines:
        task_map["mcporter:exa"] = lambda: search_mcporter(q, limit, "exa.web_search_exa", cancel_event=cancel_ev)
    if "openserp" in engines:
        task_map["openserp"] = lambda: search_openserp(q, limit, cancel_event=cancel_ev)
    if "tailnet" in engines:
        task_map["tailnet"] = lambda: search_tailnet_searxng(q, limit)
    if "firstparty" in engines:
        if _CODE_INTENT_RE.search(q):
            task_map["firstparty:github"] = lambda: search_github(q, min(limit, 6), cancel_event=cancel_ev, source="firstparty:github")
        if _PAPER_INTENT_RE.search(q):
            task_map["firstparty:arxiv"] = lambda: search_arxiv(q, min(limit, 6), cancel_event=cancel_ev)

    bucket = "zh" if is_cjk_query(q) else "en"
    ordered_names = _BANDIT.rank_arms(list(task_map.keys()), bucket=bucket)

    # Use daemon threads + Queue instead of ThreadPoolExecutor so early-exit NEVER blocks Python process exit!
    done_q: queue.Queue[tuple[str, list[dict[str, Any]], float]] = queue.Queue()

    def _worker(name: str, fn: Any) -> None:
        t0 = time.perf_counter()
        rows: list[dict[str, Any]] = []
        try:
            rows = fn() or []
            if sites:
                # Apply before early completion: off-site hits must not crowd
                # out the requested source, including on first-party routes.
                rows = [r for r in rows if _in_scope(r.get("url", ""), sites)]
        except Exception:
            rows = []
        done_q.put((name, rows, time.perf_counter() - t0))

    threads: list[threading.Thread] = []
    for name in ordered_names:
        t = threading.Thread(target=_worker, args=(name, task_map[name]), daemon=True)
        t.start()
        threads.append(t)

    grouped: dict[str, list[dict[str, Any]]] = {}
    sources_used: list[str] = []
    completed_arms: set[str] = set()
    early_satisfied = False
    total_hits = 0
    deadline = time.monotonic() + 14.0
    remaining = len(threads)
    while remaining > 0:
        wait = deadline - time.monotonic()
        if wait <= 0:
            break
        try:
            name, rows, elapsed = done_q.get(timeout=wait)
        except queue.Empty:
            break
        remaining -= 1
        completed_arms.add(name)
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            _BANDIT.record(name, bucket=bucket, rows=rows, elapsed_sec=elapsed)
        if rows:
            grouped[name] = rows
            sources_used.append(name)
            total_hits += len(rows)
            if total_hits >= limit * 2 and len(sources_used) >= 2:
                early_satisfied = True
                break
    cancel_ev.set()
    if not early_satisfied and not os.environ.get("PYTEST_CURRENT_TEST"):
        for arm in ordered_names:
            if arm not in completed_arms:
                _BANDIT.record(arm, bucket=bucket, rows=[], elapsed_sec=14.0)

    deduped = fuse_and_deduplicate(grouped)
    ranked, rr = rerank(q, deduped, top_k=limit)
    res = {
        "ok": True,
        "query": q,
        "platform": "web",
        "sources": sources_used,
        "reranker": rr,
        "count": len(ranked),
        "results": ranked,
    }
    if use_disk_cache and ranked:
        set_search_cache(ckey, res, ttl=cache_ttl)
    return res


def _usable(page: dict[str, Any]) -> bool:
    return (not page.get("error") and 200 <= int(page.get("status") or 0) < 300
            and bool((page.get("markdown") or "").strip())
            and (page.get("meta") or {}).get("text_quality") not in {"low", "incomplete"})


def _derive_followup_query(query: str, fetched_pages: list[dict[str, Any]]) -> str:
    """Refine with a short title fragment from a readable source."""
    for pg in fetched_pages:
        if not _usable(pg):
            continue
        title = re.sub(re.escape(query), " ", pg.get("title") or "", flags=re.I)
        words = re.findall(r"[^\W_]{2,}", title[:256])
        extra = []
        for term in words:
            if is_cjk_query(term) and len(term) > 8:
                # Prefer a phrase that also occurs in the body to a title cut
                # at an arbitrary character or an entire unsegmented headline.
                match = SequenceMatcher(None, term, pg["markdown"][:6000], autojunk=False).find_longest_match()
                if not 2 <= match.size <= 12:
                    continue
                term = term[match.a:match.a + match.size]
            if len(term) > 32 or term.casefold() in query.casefold() or term.isnumeric() or term.upper() in {"AND", "OR", "NOT"}:
                continue
            extra.append(term)
            if is_cjk_query(term) or len(extra) >= 5:
                break
        if extra:
            return f"{query} {' '.join(extra)}"
    return query


def deep_research(
    query: str,
    *,
    limit: int = 6,
    max_fetch: int = 4,
    rounds: int = 2,
    schema_version: int = 2,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Multi-round iterative deep_loop research (`schema_version=1|2`): search -> concurrent fetch -> follow-up round -> cited dossier."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "schema_version": schema_version}

    n_rounds = 1 if int(schema_version) <= 1 else max(1, min(int(rounds), 3))
    fetch_budget = max(0, int(max_fetch))
    seen_urls: set[str] = set()
    round_logs: list[dict[str, Any]] = []
    all_pages: list[dict[str, Any]] = []
    all_search_hits: list[dict[str, Any]] = []
    cur_query = q
    last_search_err = ""
    sites = target_sites(q)

    for ridx in range(1, n_rounds + 1):
        reuse = any(r["query"] == cur_query for r in round_logs)
        if reuse:
            # Exhaust untried sources within this round's budget, without
            # repeating a search or counting the same hits a second time.
            hits = all_search_hits
            s_ok, s_err, sources = True, "", []
        else:
            sres = federated_search(cur_query, platform="web", limit=limit)
            s_ok = bool(sres.get("ok"))
            s_err = str(sres.get("error") or "")
            sources = sres.get("sources") or []
            if not s_ok and s_err:
                last_search_err = s_err
            hits = list(sres.get("results") or []) if s_ok else []
            all_search_hits.extend(hits)
        per_round_cap = 0 if fetch_budget == 0 else (fetch_budget if ridx == 1 else max(1, fetch_budget // 2))
        pending = dict.fromkeys(
            u for h in hits if (u := str(h.get("url") or "")) and u not in seen_urls and _in_scope(u, sites)
        )
        to_fetch = list(pending)[:per_round_cap]
        if reuse and not to_fetch:
            break
        seen_urls.update(to_fetch)
        fetched: list[dict[str, Any]] = []
        if to_fetch:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(to_fetch))) as ex:
                for pg in ex.map(lambda u: fetch(u, timeout=timeout, respect_robots=True), to_fetch):
                    d = pg.to_dict()
                    if not d.get("error") and 300 <= int(d.get("status") or 0) < 400:
                        d["error"] = "unresolved_redirect"
                    if _usable(d):
                        final_url = (d.get("meta") or {}).get("final_url")
                        if not _in_scope(d["url"], sites) or (final_url and not _in_scope(final_url, sites)):
                            d["error"] = "off_site"
                        elif sites and not final_url and d.get("engine") in {"obscura", "cf-browser-run", "pinchtab", "tailnet:remote_worker"}:
                            # These transports can echo the requested URL after a redirect.
                            d["error"] = "unverified_final_url"
                        else:
                            d["url"] = final_url or d["url"]
                            seen_urls.add(d["url"])
                    d["markdown"] = (d.get("markdown") or "")[:6000]
                    fetched.append(d)
        all_pages.extend(fetched)
        round_logs.append({
            "round": ridx,
            "query": cur_query,
            "ok": s_ok,
            "error": s_err,
            "sources": sources,
            "hits": len(pending) if reuse else len(hits),
            "reused": reuse,
            "fetched": len(fetched),
        })
        if ridx < n_rounds:
            cur_query = _derive_followup_query(q, fetched)

    any_round_ok = any(r["ok"] for r in round_logs)
    if int(schema_version) <= 1:
        out_v1: dict[str, Any] = {
            "ok": any_round_ok,
            "schema_version": 1,
            "query": q,
            "search": {"count": len(all_search_hits), "results": all_search_hits[:limit]},
            "fetched": all_pages,
        }
        if not any_round_ok:
            out_v1["error"] = last_search_err or "all search rounds failed"
        return out_v1

    # Concurrent requests can land on the same original. Retain all read
    # outcomes, but do not present aliases as independent evidence.
    originals: dict[str, dict[str, Any]] = {}
    failed_fetches = []
    for page in all_pages:
        if _usable(page):
            originals.setdefault(page["url"], page)
        else:
            failed_fetches.append({
                "url": page.get("url"), "engine": page.get("engine"), "status": page.get("status"),
                "error": page.get("error") or (page.get("meta") or {}).get("text_quality") or "empty_content",
            })
    citations = [
        {
            "index": i,
            "url": p.get("url"),
            "title": p.get("title"),
            "engine": p.get("engine"),
            "status": p.get("status"),
            "chars": len(p.get("markdown") or ""),
            "archive_ref": p.get("body_sha") or (p.get("meta") or {}).get("archive_ref", ""),
        }
        for i, p in enumerate(originals.values(), 1)
    ]
    out_v2: dict[str, Any] = {
        "ok": any_round_ok,
        "schema_version": 2,
        "query": q,
        "rounds": round_logs,
        "citations": citations,
        "failed_fetches": failed_fetches,
        "fetched": all_pages,
        "search_hits": all_search_hits[: limit * 2],
    }
    if not any_round_ok:
        out_v2["error"] = last_search_err or "all search rounds failed"
    return out_v2
