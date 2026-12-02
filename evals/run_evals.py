"""Deterministic offline & local quantitative evaluation harness for web-search-crawl."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SEARCH_ROOT = ROOT / "search" / "agent-reach"
for p in (ROOT, SEARCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from core.env import ensure_utf8_stdio  # noqa: E402
from crawl import cond_cache, domain_policy  # noqa: E402
from crawl.frontier import Frontier, is_url_trap, score_url  # noqa: E402
from crawl.models import (  # noqa: E402
    Page,
    compute_shingle_f1,
    estimate_boilerplate_ratio,
    looks_challenged,
    to_markdown,
)
from crawl.hydration import extract_hydration_markdown  # noqa: E402
from memory.store import MemoryStore  # noqa: E402

ensure_utf8_stdio()
FIXTURES_PATH = ROOT / "evals" / "fixtures" / "golden_pages.json"


def eval_extraction_and_hydration() -> dict[str, Any]:
    cases = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    f1_scores: list[float] = []
    bp_ratios: list[float] = []

    for case in cases:
        cid = case["id"]
        kind = case["kind"]
        t0 = time.perf_counter()
        if kind in {"extraction", "hydration"}:
            md, txt = to_markdown(case["html"], case["url"])
            ms = (time.perf_counter() - t0) * 1000.0
            metrics = compute_shingle_f1(md, case["gold_text"])
            bp = estimate_boilerplate_ratio(md, txt)
            h_kind = ""
            if kind == "hydration":
                _, _, h_kind = extract_hydration_markdown(case["html"], case["url"], min_chars=80)
                ok = metrics["f1"] >= float(case.get("min_f1", 0.75)) and h_kind == case["expected_source"]
            else:
                ok = metrics["f1"] >= float(case.get("min_f1", 0.75))
            f1_scores.append(metrics["f1"])
            bp_ratios.append(metrics["boilerplate_ratio"])
            tokens_est = max(1, len(md) // 4)
            results.append({
                "id": cid,
                "kind": kind,
                "ok": ok,
                "ms": round(ms, 3),
                "f1": metrics["f1"],
                "precision": metrics["precision"],
                "recall": metrics["recall"],
                "boilerplate_ratio": metrics["boilerplate_ratio"],
                "online_bp_est": bp,
                "useful_tokens_per_ms": round((metrics["precision"] * tokens_est) / max(0.05, ms), 2),
                **({"hydration_source": h_kind} if h_kind else {}),
            })
        elif kind == "challenge":
            chal = looks_challenged(int(case.get("status", 200)), case["html"], "")
            ok = chal is bool(case["expected_challenged"])
            results.append({"id": cid, "kind": kind, "ok": ok, "challenged": chal})
        elif kind == "query_prune":
            full_md, _ = to_markdown(case["html"], case["url"])
            pruned_md, _ = to_markdown(case["html"], case["url"], query=case["query"])
            ok = (
                case["must_contain"].lower() in pruned_md.lower()
                and len(pruned_md) < len(full_md)
            )
            results.append({
                "id": cid,
                "kind": kind,
                "ok": ok,
                "full_chars": len(full_md),
                "pruned_chars": len(pruned_md),
                "compression_ratio": round(len(pruned_md) / max(1, len(full_md)), 3),
            })

    mean_f1 = round(sum(f1_scores) / max(1, len(f1_scores)), 4)
    mean_bp = round(sum(bp_ratios) / max(1, len(bp_ratios)), 4)
    gate_ok = all(r["ok"] for r in results) and mean_f1 >= 0.80 and mean_bp <= 0.25
    return {
        "ok": gate_ok,
        "mean_extraction_f1": mean_f1,
        "mean_boilerplate_ratio": mean_bp,
        "cases": results,
    }


def eval_cond_cache_and_affinity() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="wsc_eval_p1_") as td:
        cache_db = Path(td) / "cond_cache.db"
        aff_db = Path(td) / "affinity.db"

        # Local loopback server simulating ETag + 304 Not Modified
        etag_val = '"v1-abc"'
        hits = {"full": 0, "304": 0}

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                inm = self.headers.get("If-None-Match")
                if inm == etag_val:
                    hits["304"] += 1
                    self.send_response(304)
                    self.send_header("ETag", etag_val)
                    self.end_headers()
                    return
                hits["full"] += 1
                body = b"<html><body><article><h1>Cached Article</h1><p>" + (b"Persistent retrieval note. " * 10) + b"</p></article></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("ETag", etag_val)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_port
        import threading

        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        prev_cache = os.environ.get("WSC_COND_CACHE_DB")
        prev_aff = os.environ.get("WSC_AFFINITY_DB")
        os.environ["WSC_COND_CACHE_DB"] = str(cache_db)
        os.environ["WSC_AFFINITY_DB"] = str(aff_db)
        try:
            from crawl.engines import http_engine

            url = f"http://127.0.0.1:{port}/article"
            t0 = time.perf_counter()
            p1 = http_engine.run(url, private=True)
            cold_ms = (time.perf_counter() - t0) * 1000.0

            # Force stale ttl in cache so second call performs ETag 304 validation
            conn = cond_cache._connect(cache_db)
            conn.execute("UPDATE cond_cache SET fetched_at = fetched_at - 999999")
            t1 = time.perf_counter()
            p2 = http_engine.run(url, private=True)
            cond_ms = (time.perf_counter() - t1) * 1000.0

            # Fresh cache hit timing
            t2 = time.perf_counter()
            p3 = http_engine.run(url, private=True)
            fresh_ms = (time.perf_counter() - t2) * 1000.0

            # Affinity test: SPA domain learns 'pool' then stays on 'pool'
            spa_url = "https://spa.example.dev/app"
            domain_policy.record_outcome(spa_url, "http", ok=False, js_only=True, latency_ms=120.0)
            domain_policy.record_outcome(spa_url, "pool", ok=True, latency_ms=420.0)
            chosen_tier, _ = domain_policy.choose_tier(spa_url, explore_prob=0.0)

            cond_cache.close_connections()
            domain_policy.close_connections()
        finally:
            srv.shutdown()
            srv.server_close()
            if prev_cache is None:
                os.environ.pop("WSC_COND_CACHE_DB", None)
            else:
                os.environ["WSC_COND_CACHE_DB"] = prev_cache
            if prev_aff is None:
                os.environ.pop("WSC_AFFINITY_DB", None)
            else:
                os.environ["WSC_AFFINITY_DB"] = prev_aff

    ok = (
        p1.ok()
        and p2.ok()
        and p2.meta.get("cache_hit") == "304_not_modified"
        and p3.meta.get("cache_hit") == "fresh_ttl"
        and hits == {"full": 1, "304": 1}
        and chosen_tier == "pool"
    )
    return {
        "ok": ok,
        "cold_http_ms": round(cold_ms, 2),
        "etag_304_ms": round(cond_ms, 2),
        "fresh_cache_ms": round(fresh_ms, 2),
        "server_hits": hits,
        "learned_spa_tier": chosen_tier,
    }


def _dcg_at_k(relevances: list[float], k: int = 3) -> float:
    return sum((rel / math.log2(idx + 2)) for idx, rel in enumerate(relevances[:k]))


def _ndcg_at_k(ranked_urls: list[str], rel_map: dict[str, float], k: int = 3) -> float:
    actual = [rel_map.get(u, 0.0) for u in ranked_urls[:k]]
    ideal = sorted(rel_map.values(), reverse=True)[:k]
    idcg = _dcg_at_k(ideal, k=k)
    return 1.0 if idcg <= 1e-12 else _dcg_at_k(actual, k=k) / idcg


def _raw_rrf_rank(lists: dict[str, list[dict[str, Any]]], k: int = 60) -> list[str]:
    scores: dict[str, float] = {}
    for rows in lists.values():
        for rank, row in enumerate(rows, start=1):
            u = str(row.get("url") or "")
            if u:
                scores[u] = scores.get(u, 0.0) + 1.0 / (k + rank)
    return [u for u, _ in sorted(scores.items(), key=lambda x: (-x[1], x[0]))]


def eval_phase2_retrieval_and_rerank() -> dict[str, Any]:
    from agent_reach.reading import dedup, rerank, router
    from telemetry import ledger

    corpus = [
        {
            "query": "FlashRank ONNX reranker CPU latency",
            "lists": {
                "brave": [
                    {"url": "https://seo.example.com/clickbait?utm_source=ads", "title": "Top 10 Tech Tools Today", "snippet": "Sign up for our weekly gadget deals and discount coupons now.", "score": 0.96},
                    {"url": "https://github.com/PrithivirajDamodaran/FlashRank", "title": "FlashRank Lite Reranking Library", "snippet": "Ultra-lite & super-fast ONNX cross-encoder reranking running on pure CPU.", "score": 0.72},
                ],
                "tavily": [
                    {"url": "https://seo.example.com/clickbait", "title": "Top 10 Tech Tools Today", "snippet": "Sign up for our weekly gadget deals and discount coupons now.", "score": 0.91},
                    {"url": "https://arxiv.org/abs/2402.00001", "title": "CPU Cross-Encoder Reranking Benchmark", "snippet": "FlashRank ONNX ms-marco-MiniLM-L-12-v2 reduces tail reranking latency.", "score": 0.85},
                ],
            },
            "gold": {
                "https://github.com/PrithivirajDamodaran/FlashRank": 1.0,
                "https://arxiv.org/abs/2402.00001": 1.0,
            },
        },
        {
            "query": "SQLite FTS5 LanceDB hybrid retrieval convex combination",
            "lists": {
                "exa": [
                    {"url": "https://random-blog.example.net/coffee", "title": "Best Pour Over Coffee Grind", "snippet": "Water temperature and burr grinder settings for morning espresso.", "score": 0.94},
                    {"url": "https://lancedb.com/docs/hybrid-search", "title": "LanceDB Hybrid Vector & FTS Search", "snippet": "Combine BM25 full-text and LanceDB columnar vectors via calibrated convex fusion.", "score": 0.78},
                ],
                "ddgs": [
                    {"url": "https://sqlite.org/fts5.html", "title": "SQLite FTS5 Extension Documentation", "snippet": "FTS5 virtual table supports BM25 lexical ranking for local hybrid retrieval.", "score": 0.65},
                ],
            },
            "gold": {
                "https://lancedb.com/docs/hybrid-search": 1.0,
                "https://sqlite.org/fts5.html": 1.0,
            },
        },
    ]

    rrf_ndcgs: list[float] = []
    conv_ndcgs: list[float] = []
    conv_recalls: list[float] = []
    total_before_dedup = 0
    total_after_dedup = 0
    rerank_backends: set[str] = set()

    for item in corpus:
        rrf_urls = _raw_rrf_rank(item["lists"])
        rrf_ndcgs.append(_ndcg_at_k(rrf_urls, item["gold"], k=3))

        fused = rerank.convex_fuse(item["lists"], query=item["query"])
        raw_cnt = sum(len(v) for v in item["lists"].values())
        deduped = dedup.deduplicate_results(fused)
        total_before_dedup += raw_cnt
        total_after_dedup += len(deduped)
        ranked, meta = rerank.rerank_items(item["query"], deduped, backend="auto")
        rerank_backends.add(str(meta.get("reranker") or ""))
        ranked_keys = [dedup.canonical_url_key(r["url"]) for r in ranked]
        gold_keys = {dedup.canonical_url_key(u): rel for u, rel in item["gold"].items()}
        conv_ndcgs.append(_ndcg_at_k(ranked_keys, gold_keys, k=3))
        hits = sum(1 for u in ranked_keys[:3] if u in gold_keys)
        conv_recalls.append(hits / max(1, len(gold_keys)))

    with tempfile.TemporaryDirectory(prefix="wsc_eval_p2_") as td:
        tel_db = str(Path(td) / "tel.db")
        br = router.BanditRouter(explore_eps=0.0)
        for _ in range(4):
            br.record_outcome(platform="web", engine="tavily", usable=True, total_ms=190.0, returned=5, db_path=tel_db)
            br.record_outcome(platform="web", engine="parallel", usable=True, total_ms=650.0, returned=3, db_path=tel_db)
            br.record_outcome(platform="web", engine="exa", usable=False, total_ms=2400.0, blocked=True, db_path=tel_db)
        ordered = br.rank_engines(["exa", "tavily", "parallel"], query="FlashRank benchmark", rng=random.Random(7), db_path=tel_db)
        ledger.close_connections()

    mean_rrf_ndcg = round(sum(rrf_ndcgs) / len(rrf_ndcgs), 4)
    mean_conv_ndcg = round(sum(conv_ndcgs) / len(conv_ndcgs), 4)
    mean_recall = round(sum(conv_recalls) / len(conv_recalls), 4)
    dedup_ratio = round(1.0 - (total_after_dedup / max(1, total_before_dedup)), 4)
    ok = (
        mean_conv_ndcg >= mean_rrf_ndcg
        and mean_conv_ndcg >= 0.85
        and mean_recall >= 0.99
        and ordered[0] == "tavily"
    )
    return {
        "ok": ok,
        "rrf_baseline_ndcg_at_3": mean_rrf_ndcg,
        "convex_rerank_ndcg_at_3": mean_conv_ndcg,
        "convex_rerank_recall_at_3": mean_recall,
        "dedup_reduction_ratio": dedup_ratio,
        "bandit_top_engine": ordered[0],
        "rerank_backends": sorted(rerank_backends),
    }


def eval_phase3_memory_and_frontier() -> dict[str, Any]:
    traps = [
        "https://shop.example.com/list?sort=price",
        "https://example.com/a/b/a/b",
        "https://example.com/assets/banner.png",
        "https://example.com/wp-login.php",
    ]
    clean_urls = [
        "https://docs.example.org/guide/hybrid-search",
        "https://arxiv.org/pdf/2501.00001.pdf",
    ]
    trap_hits = sum(1 for u in traps if is_url_trap(u))
    clean_hits = sum(1 for u in clean_urls if not is_url_trap(u))
    trap_block_rate = round(trap_hits / len(traps), 4)

    with tempfile.TemporaryDirectory(prefix="wsc_eval_p3_") as td:
        td_path = Path(td)
        st = MemoryStore(td_path / "mem")
        fr = Frontier(td_path / "frontier.sqlite")
        try:
            now = time.time()
            st.ingest_page(
                Page(
                    url="https://docs.example.org/hybrid",
                    status=200,
                    title="Hybrid SQLite LanceDB Architecture",
                    markdown="SQLite FTS5 lexical BM25 combined with LanceDB vectors yields resilient local retrieval.",
                    engine="http",
                ),
                now=now,
            )
            st.ingest_page(
                Page(
                    url="https://zh.example.org/frontier",
                    status=200,
                    title="礼貌前沿队列架构",
                    markdown="基于指数退避、Retry-After 遵守与最佳优先调度的礼貌前沿队列可以避免触发目标站点的限流封锁，显著提升中文技术语料抓取成功率。",
                    engine="pool",
                ),
                now=now,
            )
            q_en = st.hybrid_query("LanceDB SQLite FTS5 local retrieval", top_k=1, now=now + 1)
            q_zh = st.hybrid_query("礼貌前沿队列 指数退避", top_k=1, now=now + 1)

            fr.add("https://low.example.org/list?page=5", 2, query="hybrid docs")
            fr.add("https://high.example.org/llms.txt", 1, query="hybrid docs")
            fr.record_host_throttle("https://low.example.org/list?page=5", status=429, retry_after_sec=30.0)
            claimed = [u for u, _ in fr.claim_pending(5)]
            prio_ok = (
                score_url("https://high.example.org/llms.txt", query="hybrid docs")
                > score_url("https://low.example.org/list?page=5", query="hybrid docs", depth=2)
                and claimed == ["https://high.example.org/llms.txt"]
            )
            stats = st.stats()
        finally:
            fr.close()
            st.close()

    ok = (
        trap_block_rate == 1.0
        and clean_hits == len(clean_urls)
        and q_en["count"] == 1
        and q_en["items"][0]["url"] == "https://docs.example.org/hybrid"
        and q_zh["count"] == 1
        and q_zh["items"][0]["url"] == "https://zh.example.org/frontier"
        and prio_ok
        and bool(stats.get("vector_ready"))
    )
    return {
        "ok": ok,
        "trap_block_rate": trap_block_rate,
        "en_memory_hit": q_en["items"][0]["url"] if q_en["items"] else "",
        "zh_memory_hit": q_zh["items"][0]["url"] if q_zh["items"] else "",
        "frontier_best_first_and_429_respect": prio_ok,
        "vector_backend": stats.get("vector_backend", ""),
        "vector_ready": bool(stats.get("vector_ready")),
    }


def eval_phase4_deep_loop() -> dict[str, Any]:
    from agent_reach.reading import research

    pages = {
        "https://blog.example.com/summary": "Blog overview citing primary paper https://arxiv.org/abs/2501.00001 for details.",
        "https://arxiv.org/abs/2501.00001": "Primary paper reports 92% recall at 45ms latency in 2026 evaluation.",
        "https://vendor.example.io/report": "Vendor report claims 42% recall at 420ms latency in 2024 test.",
        "https://docs.python.org/3/library/sqlite3.html": "Python sqlite3 WAL mode supports concurrent local FTS5 reads.",
    }

    def fake_search(platform, query, **_kw):
        ql = query.lower()
        if "sqlite3" in ql:
            return {
                "state": "ok",
                "data": [{"url": "https://docs.python.org/3/library/sqlite3.html", "title": "Python sqlite3", "snippet": "sqlite3 WAL FTS5 guide"}],
            }
        return {
            "state": "ok",
            "data": [
                {"url": "https://blog.example.com/summary", "title": "Overview", "snippet": "recall latency paper summary"},
                {"url": "https://vendor.example.io/report", "title": "Vendor Report", "snippet": "recall latency vendor evaluation"},
            ],
        }

    def fake_read(url, **_kw):
        return {"state": "read_ok", "text": pages[url], "resolved_url": url}

    with tempfile.TemporaryDirectory(prefix="wsc_eval_p4_") as td:
        plan = {
            "schema_version": 2,
            "questions": [
                {"id": "q1", "text": "recall latency evaluation"},
                {"id": "q2", "text": "sqlite3 WAL FTS5"},
            ],
            "queries": [
                {"id": "init1", "question_id": "q1", "platform": "web", "query": "recall latency evaluation"},
            ],
            "claims": [
                {
                    "id": "c1",
                    "question_id": "q1",
                    "text": "Primary paper reports 92% recall at 45ms latency in 2026 evaluation.",
                    "evidence": [
                        {
                            "source_url": "https://arxiv.org/abs/2501.00001",
                            "quote": "Primary paper reports 92% recall at 45ms latency in 2026 evaluation.",
                        }
                    ],
                }
            ],
            "max_iterations": 3,
            "chase_links": True,
            "offload_dir": td,
            "budget": {"seconds": 30, "requests": 16, "pages": 8, "chars": 40000},
        }
        res = research.run(plan, search=fake_search, read=fake_read)
        offloaded_ok = all(Path(d["offload_path"]).is_file() for d in res["documents"])

    ok = (
        res["schema_version"] == 2
        and res["stop_reason"] == "all_questions_covered"
        and any(c["url"] == "https://arxiv.org/abs/2501.00001" for c in res["chased_links"])
        and res["audit_summary"]["claims_quote_matched"] == 1
        and res["audit_summary"]["contradictions_count"] >= 1
        and offloaded_ok
    )
    return {
        "ok": ok,
        "stop_reason": res["stop_reason"],
        "iterations": len(res["iterations"]),
        "chased_links": len(res["chased_links"]),
        "claims_quote_matched": res["audit_summary"]["claims_quote_matched"],
        "contradictions_detected": res["audit_summary"]["contradictions_count"],
        "offloaded_files": res["audit_summary"]["offloaded_files_count"],
    }


def run_all() -> dict[str, Any]:
    ext = eval_extraction_and_hydration()
    cache_aff = eval_cond_cache_and_affinity()
    p2 = eval_phase2_retrieval_and_rerank()
    p3 = eval_phase3_memory_and_frontier()
    p4 = eval_phase4_deep_loop()
    phases = {
        "phase1_extraction_hydration": ext,
        "phase1_cache_and_affinity": cache_aff,
        "phase2_retrieval_rerank": p2,
        "phase3_memory_and_frontier": p3,
        "phase4_deep_loop": p4,
    }
    return {
        "ok": all(v.get("ok") for v in phases.values()),
        "phases": phases,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Run web-search-crawl golden evaluation harness")
    ap.add_argument("--json", action="store_true", help="print compact JSON report")
    args = ap.parse_args()
    rep = run_all()
    print(json.dumps(rep, ensure_ascii=False, indent=None if args.json else 2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
