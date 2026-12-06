"""Federated multi-engine search delegating directly to installed OSS tools (`ddgs`, `openserp`, `mcporter`, `opencli`, `gh`/`twitter`/`xhs`/`bili`, Tailnet `SearXNG`), Rust `rensa` dedup, and RTX 5070 Ti `Qwen3-Reranker-0.6B` / `FlashRank`."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from wsc.config import find_bin, is_module_enabled, run_cmd
from wsc.gpu import get_sidecar
from wsc.net_guard import NetGuardError, is_tailnet_cgnat_url, scrub_credentials, validate_public_url

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CN_NOISE_DOMAINS = frozenset({"baidu.com", "zhidao.baidu.com", "baijiahao.baidu.com", "sohu.com", "163.com", "sina.com.cn", "360doc.com"})
_SEARCH_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: dict[tuple[str, str, int, tuple[str, ...]], tuple[float, dict[str, Any]]] = {}
_FLASHRANK_LOCK = threading.Lock()
_FLASHRANK_RANKER: Any = None
_PLATFORM_DOMAIN_MAP = {
    "xhs": "xiaohongshu.com",
    "xiaohongshu": "xiaohongshu.com",
    "bili": "bilibili.com",
    "bilibili": "bilibili.com",
    "hackernews": "news.ycombinator.com",
    "hn": "news.ycombinator.com",
    "twitter": "x.com",
    "x": "x.com",
}


def _is_cjk_query(q: str) -> bool:
    return bool(_CJK_RE.search(q or ""))


def _clean_rows(rows: list[dict[str, Any]], *, query: str, source: str) -> list[dict[str, Any]]:
    is_cjk = _is_cjk_query(query)
    out: list[dict[str, Any]] = []
    for r in rows:
        url = str(r.get("url") or r.get("href") or r.get("link") or "").strip()
        if not url:
            continue
        try:
            validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError:
            continue
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        title = str(r.get("title") or "").strip()
        snippet = str(r.get("snippet") or r.get("body") or r.get("content") or r.get("description") or "").strip()[:500]
        if not is_cjk and (host in _CN_NOISE_DOMAINS or any(host.endswith("." + d) for d in _CN_NOISE_DOMAINS)):
            continue
        out.append({"title": title, "url": scrub_credentials(url), "snippet": snippet, "source": source})
    return out


def _search_ddgs(query: str, limit: int) -> list[dict[str, Any]]:
    try:
        from ddgs import DDGS

        raw = list(DDGS().text(query, max_results=max(1, min(limit, 20))))
        return _clean_rows(raw, query=query, source="ddgs")
    except Exception:
        return []


def _search_openserp(query: str, limit: int, engine: str = "bing") -> list[dict[str, Any]]:
    exe = find_bin("openserp.exe", "openserp")
    if not exe:
        return []
    try:
        rc, out_b, _ = run_cmd([exe, "search", engine, query, "--limit", str(limit), "--log_level", "error"], timeout=25.0)
        if rc != 0:
            return []
        txt = out_b.decode("utf-8", errors="replace").strip()
        m = re.search(r"\[.*\]", txt, re.S)
        data = json.loads(m.group(0)) if m else []
        return _clean_rows(data if isinstance(data, list) else [], query=query, source=f"openserp:{engine}")
    except Exception:
        return []


def _search_mcporter(query: str, limit: int, tool: str = "open-websearch.search") -> list[dict[str, Any]]:
    exe = find_bin("mcporter.cmd", "mcporter.exe", "mcporter")
    if not exe:
        return []
    try:
        arg_json = json.dumps({"query": query, "limit": limit} if "open-websearch" in tool else {"query": query, "numResults": limit})
        rc, out_b, _ = run_cmd([exe, "call", tool, "--args", arg_json], timeout=25.0)
        if rc != 0:
            return []
        txt = out_b.decode("utf-8", errors="replace").strip()
        rows: list[dict[str, Any]] = []
        try:
            obj = json.loads(txt)
            items = obj.get("results") if isinstance(obj, dict) else obj
            if isinstance(items, list):
                rows = [x for x in items if isinstance(x, dict)]
        except ValueError:
            for url in re.findall(r"https?://[^\s)\"'>]+", txt)[:limit]:
                rows.append({"title": url, "url": url, "snippet": ""})
        return _clean_rows(rows, query=query, source=f"mcporter:{tool}")
    except Exception:
        return []


def _search_github(query: str, limit: int) -> list[dict[str, Any]]:
    exe = find_bin("gh.exe", "gh")
    if not exe:
        return []
    try:
        rc, out_b, _ = run_cmd([exe, "search", "repos", query, "--limit", str(limit), "--json", "fullName,url,description,stargazersCount"], timeout=15.0)
        if rc != 0:
            return []
        rows = [
            {"title": r.get("fullName", ""), "url": r.get("url", ""), "snippet": f"[★{r.get('stargazersCount', 0)}] {r.get('description') or ''}"}
            for r in json.loads(out_b.decode("utf-8", "replace"))
        ]
        return _clean_rows(rows, query=query, source="gh_cli")
    except Exception:
        return []


def _search_tailnet_searxng(query: str, limit: int) -> list[dict[str, Any]]:
    base = os.environ.get("WSC_TAILNET_SEARXNG_URL", "").strip().rstrip("/")
    if not base or not is_tailnet_cgnat_url(base):
        return []
    try:
        qs = urllib.parse.urlencode({"q": query, "format": "json"})
        req = urllib.request.Request(f"{base}/search?{qs}", headers={"Accept": "application/json"})
        if tok := os.environ.get("WSC_TAILNET_TOKEN", "").strip():
            req.add_header("Authorization", f"Bearer {tok}")
        with urllib.request.urlopen(req, timeout=12.0) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        return _clean_rows((data.get("results") or [])[:limit], query=query, source="tailnet:searxng")
    except Exception:
        return []


def _search_platform_cli(platform: str, query: str, limit: int) -> list[dict[str, Any]]:
    """Delegate social/vertical search directly to installed OSS CLIs (`gh`, `twitter`, `xhs`, `bili`, `opencli`)."""
    p = platform.strip().lower()
    if p == "github":
        return _search_github(query, limit)
    for alias, bins, cmd_tail in (
        ({"twitter", "x"}, ("twitter.cmd", "twitter.exe", "twitter"), ["search", query, "--json"]),
        ({"xhs", "xiaohongshu"}, ("xhs.exe", "xhs"), ["search", query, "--json"]),
        ({"bili", "bilibili"}, ("bili.exe", "bili"), ["search", query, "--json"]),
    ):
        if p in alias and (exe := find_bin(*bins)):
            try:
                rc, out_b, _ = run_cmd([exe, *cmd_tail], timeout=25.0)
                if rc == 0:
                    data = json.loads(out_b.decode("utf-8", "replace"))
                    items = data if isinstance(data, list) else data.get("tweets") or data.get("items") or data.get("results") or []
                    return _clean_rows([x for x in items if isinstance(x, dict)][:limit], query=query, source=f"{p}_cli")
            except Exception:
                pass
    if exe := find_bin("opencli.cmd", "opencli"):
        try:
            rc, out_b, _ = run_cmd([exe, p, "search", query, "-f", "json"], timeout=30.0)
            if rc == 0:
                data = json.loads(out_b.decode("utf-8", "replace"))
                items = data if isinstance(data, list) else data.get("items") or data.get("results") or []
                return _clean_rows([x for x in items if isinstance(x, dict)][:limit], query=query, source=f"opencli:{p}")
        except Exception:
            pass
    return []


def _tokenize_for_rensa(text: str) -> list[str]:
    low = (text or "").lower()
    toks = re.findall(r"[a-z0-9_]{2,}", low)
    cjk = [c for c in low if "\u4e00" <= c <= "\u9fff"]
    toks.extend(cjk[i] + cjk[i + 1] for i in range(max(0, len(cjk) - 1)))
    return toks or cjk


def deduplicate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fuse duplicate URLs with RRF boost, then deduplicate near-duplicate snippets via Rust `rensa.RMinHashLSH`."""
    by_url: dict[str, dict[str, Any]] = {}
    rrf: dict[str, float] = {}
    for rank, r in enumerate(rows, 1):
        u = r["url"].rstrip("/").lower()
        rrf[u] = rrf.get(u, 0.0) + 1.0 / (30.0 + rank)
        if u not in by_url or len(r.get("snippet", "")) > len(by_url[u].get("snippet", "")):
            by_url[u] = r
    uniq = sorted(by_url.values(), key=lambda r: rrf.get(r["url"].rstrip("/").lower(), 0.0), reverse=True)
    if len(uniq) <= 2:
        return uniq
    try:
        from rensa import RMinHash, RMinHashLSH

        lsh = RMinHashLSH(threshold=0.8, num_perm=64, num_bands=16)
        kept: list[dict[str, Any]] = []
        for idx, r in enumerate(uniq):
            mh = RMinHash(num_perm=64, seed=42)
            toks = _tokenize_for_rensa(f"{r['title']} {r['snippet']}")
            if toks:
                mh.update(toks)
                if not lsh.query(mh):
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

            _FLASHRANK_RANKER = Ranker()
        return _FLASHRANK_RANKER


def rerank(query: str, rows: list[dict[str, Any]], *, top_k: int = 10) -> tuple[list[dict[str, Any]], str]:
    """Rerank via local RTX 5070 Ti `Qwen3-Reranker-0.6B`, falling back to memoized `FlashRank` ONNX or passthrough."""
    if len(rows) <= 1:
        return rows[:top_k], "passthrough"
    docs = [f"{r.get('title', '')}. {r.get('snippet', '')}".strip() for r in rows]

    sc = get_sidecar("rerank", timeout=20.0)
    if sc is not None:
        try:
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


def federated_search(
    query: str,
    *,
    platform: str = "web",
    limit: int = 10,
    engines: tuple[str, ...] = ("ddgs", "mcporter", "exa", "openserp", "tailnet"),
    cache_ttl: float = 120.0,
) -> dict[str, Any]:
    """Run parallel OSS search engines, deduplicate via Rust `rensa`, and rerank via RTX 5070 Ti Qwen3."""
    if not is_module_enabled("search_oss"):
        return {"ok": False, "error": "detached: search_oss disabled", "results": []}
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "results": []}

    plat = (platform or "web").strip().lower()
    ckey = (q.lower(), plat, int(limit), tuple(engines))
    if cache_ttl > 0:
        with _SEARCH_CACHE_LOCK:
            hit = _SEARCH_CACHE.get(ckey)
            if hit is not None and hit[0] > time.monotonic():
                return {**hit[1], "cached": True}

    if plat != "web":
        raw = _search_platform_cli(plat, q, limit)
        if not raw:
            dom = _PLATFORM_DOMAIN_MAP.get(plat, plat if "." in plat else f"{plat}.com")
            raw = _search_ddgs(f"site:{dom} {q}", limit)
        deduped = deduplicate(raw)
        ranked, rr = rerank(q, deduped, top_k=limit)
        res = {"ok": True, "query": q, "platform": plat, "reranker": rr, "count": len(ranked), "results": ranked}
        if cache_ttl > 0 and ranked:
            with _SEARCH_CACHE_LOCK:
                if len(_SEARCH_CACHE) > 256:
                    _SEARCH_CACHE.clear()
                _SEARCH_CACHE[ckey] = (time.monotonic() + cache_ttl, res)
        return res

    tasks = []
    if "ddgs" in engines:
        tasks.append(("ddgs", lambda: _search_ddgs(q, limit)))
    if "mcporter" in engines:
        tasks.append(("mcporter:open-websearch", lambda: _search_mcporter(q, limit, "open-websearch.search")))
    if "exa" in engines:
        tasks.append(("mcporter:exa", lambda: _search_mcporter(q, limit, "exa.web_search_exa")))
    if "openserp" in engines:
        tasks.append(("openserp", lambda: _search_openserp(q, limit)))
    if "tailnet" in engines:
        tasks.append(("tailnet", lambda: _search_tailnet_searxng(q, limit)))

    merged: list[dict[str, Any]] = []
    sources_used: list[str] = []
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(tasks)))
    try:
        futs = {ex.submit(fn): name for name, fn in tasks}
        try:
            for fut in concurrent.futures.as_completed(futs, timeout=14.0):
                name = futs[fut]
                try:
                    rows = fut.result(timeout=0.1)
                    if rows:
                        merged.extend(rows)
                        sources_used.append(name)
                        if len(merged) >= limit * 2 and len(sources_used) >= 2:
                            break
                except Exception:
                    pass
        except concurrent.futures.TimeoutError:
            pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    deduped = deduplicate(merged)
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
    if cache_ttl > 0 and ranked:
        with _SEARCH_CACHE_LOCK:
            if len(_SEARCH_CACHE) > 256:
                _SEARCH_CACHE.clear()
            _SEARCH_CACHE[ckey] = (time.monotonic() + cache_ttl, res)
    return res
