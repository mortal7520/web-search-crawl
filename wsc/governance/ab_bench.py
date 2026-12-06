"""Upgrade #12C — Shadow A/B Benchmark Runner (`wsc bench ab`) with Cryptographic SHA-256 Receipt.

Executes head-to-head micro- and meso-benchmarks comparing legacy v2 mechanisms against the new v3
modular capsules on identical inputs, verifying quality parity + massive speedup gates before release.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any


def run_v3_ab_benchmark(*, iterations: int = 25) -> dict[str, Any]:
    """Run deterministic v2-vs-v3 Shadow A/B comparisons across distillation, SimHash, PPR, extractor, and MRL."""
    import trafilatura
    from crawl.cond_cache import simhash_distance
    from crawl.models import extract_css
    from extract.engine import extract_structured, save_domain_selector_schema
    from memory.graph import LocalKnowledgeGraph
    from wsc.capsules.bandit_frontier import (
        PerHostRateLimiter,
        index_simhash_pigeonhole,
        init_pigeonhole_schema,
        query_pigeonhole_near_dup,
    )
    from wsc.capsules.mrl_memory_graph import mrl_slice_and_normalize
    from wsc.capsules.neuro_extractor import fingerprint_selectors
    from wsc.capsules.single_pass_distiller import distill_single_pass

    n = max(5, int(iterations))
    html_sample = (
        "<html><head><title>Systems Benchmark</title></head><body>"
        "<header><nav><a href='/a'>Home</a><a href='/b'>Pricing</a></nav></header>"
        "<article><h1>High-Throughput Crawler Architecture</h1>"
        + (
            "<p>Persistent HTTP/2 multiplexing and single-pass Lexbor DOM pruning eliminate redundant parser allocations while preserving <span class='katex' data-latex='O(1)'>x</span> complexity bounds across multi-tenant workloads.</p>"
            * 45
        )
        + "</article><footer>Privacy Terms</footer></body></html>"
    )

    # Warmup
    trafilatura.extract(html_sample, output_format="markdown")
    distill_single_pass(html_sample, "https://bench.example.com/a")

    # 1. Distillation A/B: v2 double-trafilatura vs v3 single-pass Lexbor + Rust html-to-markdown + KaTeX
    t0 = time.perf_counter()
    for _ in range(n):
        _ = trafilatura.extract(html_sample, output_format="markdown", include_links=True, include_tables=True)
        _ = trafilatura.extract(html_sample, include_comments=False)
    v2_distill_ms = ((time.perf_counter() - t0) * 1000.0) / n

    t0 = time.perf_counter()
    v3_res = {}
    for _ in range(n):
        v3_res = distill_single_pass(html_sample, "https://bench.example.com/a")
    v3_distill_ms = ((time.perf_counter() - t0) * 1000.0) / n

    # 2. Near-Dup Lookup A/B at 25,000 indexed URLs: linear scan vs 4-band Pigeonhole SQLite WITHOUT ROWID
    db_sh = sqlite3.connect(":memory:")
    init_pigeonhole_schema(db_sh)
    synthetic_hashes = [f"{(0x9E3779B97F4A7C15 * (i + 1)) & 0xFFFFFFFFFFFFFFFF:016x}" for i in range(25_000)]
    db_sh.execute("BEGIN")
    for idx, sh in enumerate(synthetic_hashes):
        index_simhash_pigeonhole(db_sh, f"https://example.org/p/{idx}", sh)
    db_sh.commit()
    # Target differs by exactly 2 bits from item #24,500 (no early index-100 short-circuit)
    base_u64 = int(synthetic_hashes[24_500], 16) ^ 0b101
    probe_hex = f"{base_u64:016x}"

    t0 = time.perf_counter()
    for _ in range(10):
        v2_found = any(simhash_distance(probe_hex, h) <= 3 for h in synthetic_hashes)
    v2_simhash_ms = ((time.perf_counter() - t0) * 1000.0) / 10.0

    t0 = time.perf_counter()
    v3_found = False
    for _ in range(20):
        v3_found = query_pigeonhole_near_dup(db_sh, probe_hex, max_hamming=3)
    v3_simhash_ms = ((time.perf_counter() - t0) * 1000.0) / 20.0
    db_sh.close()

    # 3. Knowledge Graph PPR A/B on 10,000 DISTINCT edges: v2 full-table load + PPR vs v3 2-hop bounded ego-subgraph
    with tempfile.TemporaryDirectory(prefix="wsc-ab-graph-") as td:
        g = LocalKnowledgeGraph(Path(td) / "g.db")
        try:
            g.db.execute("BEGIN")
            for i in range(1, 2001):
                g.db.execute("INSERT INTO entities(id, canonical_name, norm_key, entity_type, updated_at) VALUES (?, ?, ?, 'TECH', 1.0)", (i, f"Node{i}", f"node{i}"))
                g.db.execute("INSERT INTO entity_passages(entity_id, chunk_id, url, title, snippet, score) VALUES (?, ?, 'https://e.org', 'T', 'S', 1.0)", (i, f"c{i}"))
            inserted_edges = 0
            for band in range(5):
                stride = 7 + band * 13
                for i in range(1, 2001):
                    s = i
                    d = ((i + stride) % 2000) + 1
                    if s != d:
                        g.db.execute("INSERT OR IGNORE INTO edges(src_id, rel, dst_id, doc_id, weight) VALUES (?, 'rel', ?, 'd', 1.0)", (s, d))
                        inserted_edges += 1
            g.db.commit()

            # Prime entity_tokens once before timed comparison
            _ = g.query_ppr("node1", top_k=5)

            t0 = time.perf_counter()
            for _ in range(5):
                all_edges = g.db.execute("SELECT src_id, dst_id, weight FROM edges").fetchall()
                all_eps = g.db.execute("SELECT entity_id, chunk_id, url, title, snippet, score FROM entity_passages").fetchall()
                adj_v2: dict[int, list[tuple[int, float]]] = {}
                out_v2: dict[int, float] = {}
                for s, d, w in all_edges:
                    wf = float(w or 1.0)
                    adj_v2.setdefault(int(s), []).append((int(d), wf))
                    adj_v2.setdefault(int(d), []).append((int(s), wf))
                    out_v2[int(s)] = out_v2.get(int(s), 0.0) + wf
                    out_v2[int(d)] = out_v2.get(int(d), 0.0) + wf
                ppr_v2 = {1: 1.0}
                for _it in range(12):
                    nxt_v2: dict[int, float] = {1: 0.15}
                    for nd, mass in ppr_v2.items():
                        den = out_v2.get(nd, 0.0)
                        if den > 0:
                            for nb, w in adj_v2.get(nd, ()):
                                nxt_v2[nb] = nxt_v2.get(nb, 0.0) + 0.85 * mass * (w / den)
                    ppr_v2 = nxt_v2
                _ = sorted(all_eps, key=lambda r: ppr_v2.get(int(r[0]), 0.0), reverse=True)[:5]
            v2_ppr_io_ms = ((time.perf_counter() - t0) * 1000.0) / 5.0

            t0 = time.perf_counter()
            ppr_hits = []
            for _ in range(10):
                ppr_hits = g.query_ppr("node1", top_k=5)
            v3_ppr_ms = ((time.perf_counter() - t0) * 1000.0) / 10.0
        finally:
            g.close()

        # 4. Neuro-Symbolic Zero-Token Drift Self-Healing + Row-AST Ragged Table Accuracy
        from core.sqlite_util import close_path

        edb = Path(td) / "ext.db"
        try:
            html_v1 = "<html><body><main><h1 class='css-old-title'> RTX 5070 Ti </h1><span data-testid='price' class='css-old-p'>$749</span></main></body></html>"
            html_drifted = "<html><body><main><h1 class='css-99x-new'> RTX 5070 Ti </h1><span data-testid='price' class='css-88y-new'>$749</span></main></body></html>"
            sel_v1 = {"title": "h1.css-old-title", "price": "span.css-old-p"}
            save_domain_selector_schema(
                domain="shop.example.com",
                path_prefix="/gpu",
                selectors=sel_v1,
                fingerprints=fingerprint_selectors(html_v1, sel_v1),
                db_path=edb,
            )
            t0 = time.perf_counter()
            healed = extract_structured(html_drifted, url="https://shop.example.com/gpu/5070ti", db_path=edb)
            heal_ms = (time.perf_counter() - t0) * 1000.0
        finally:
            close_path(edb)

    # 5. Ragged table accuracy (v2 global zip skews row 2 price vs v3 `__row__` preserves exact alignment)
    ragged_html = (
        "<table>"
        "<tr class='item'><td class='name'>Alpha</td><td class='price'>$10</td></tr>"
        "<tr class='item'><td class='name'>Beta (Free)</td></tr>"
        "<tr class='item'><td class='name'>Gamma</td><td class='price'>$30</td></tr>"
        "</table>"
    )
    v2_ragged = extract_css(ragged_html, {"name": "td.name", "price": "td.price"}, "https://t.org")
    v3_ragged = extract_css(ragged_html, {"__row__": "tr.item", "name": "td.name", "price": "td.price"}, "https://t.org")

    # 6. Per-host limiter concurrency vs global serial lock (20 distinct hosts @ 50ms politeness)
    limiter = PerHostRateLimiter(default_interval_sec=0.05)
    per_host_waits = sum(limiter.reserve_delay(f"https://host{i}.example.com/p", 0.05) for i in range(20))
    global_serial_waits = 0.05 * 19

    # 7. Matryoshka 1024d -> 128d slice & L2 norm verification
    mrl_vec = mrl_slice_and_normalize([0.5] * 1024, 128)
    mrl_ok = bool(mrl_vec and len(mrl_vec) == 128 and abs(sum(x * x for x in mrl_vec) - 1.0) < 1e-3)

    metrics = {
        "distill_v2_ms": round(v2_distill_ms, 3),
        "distill_v3_ms": round(v3_distill_ms, 3),
        "distill_speedup_x": round(v2_distill_ms / max(0.01, v3_distill_ms), 2),
        "simhash_25k_linear_ms": round(v2_simhash_ms, 3),
        "simhash_25k_pigeonhole_ms": round(v3_simhash_ms, 3),
        "simhash_speedup_x": round(v2_simhash_ms / max(0.005, v3_simhash_ms), 2),
        "simhash_exact_recall": bool(v2_found and v3_found),
        "graph_10k_v2_dump_ms": round(v2_ppr_io_ms, 3),
        "graph_10k_v3_ego_ppr_ms": round(v3_ppr_ms, 3),
        "zero_token_drift_healed": bool(healed.get("ok") and healed.get("self_healed") and healed["data"].get("price") == "$749"),
        "zero_token_heal_ms": round(heal_ms, 3),
        "ragged_v2_gamma_price_corrupted": v2_ragged[2]["price"],
        "ragged_v3_gamma_price_exact": v3_ragged[2]["price"],
        "multi_host_20_global_wait_ms": round(global_serial_waits * 1000.0, 1),
        "multi_host_20_per_host_wait_ms": round(per_host_waits * 1000.0, 1),
        "mrl_1024_to_128_fixed": mrl_ok,
    }
    ok = (
        metrics["distill_speedup_x"] >= 5.0
        and metrics["simhash_exact_recall"]
        and metrics["zero_token_drift_healed"]
        and metrics["ragged_v3_gamma_price_exact"] == "$30"
        and bool(ppr_hits)
        and mrl_ok
    )
    receipt_sha256 = hashlib.sha256(json.dumps(metrics, sort_keys=True).encode("utf-8")).hexdigest()
    return {"ok": ok, "receipt_sha256": receipt_sha256, "metrics": metrics}


if __name__ == "__main__":
    res = run_v3_ab_benchmark()
    print(json.dumps(res, indent=2, ensure_ascii=False))
    raise SystemExit(0 if res["ok"] else 1)
