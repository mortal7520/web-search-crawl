"""L5 honest, reproducible micro-benchmark suite writing SHA-256 receipt to `STATUS_DIR/bench_receipt.json`."""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from wsc.fetch.distill import html_to_md
from wsc.kernel.cache import cached_http_get, close_all
from wsc.kernel.config import STATUS_DIR
from wsc.search.fusion import fuse_and_deduplicate
from wsc.store.memory import MemoryStore


def run_honest_bench(*, write_receipt: bool = True) -> dict[str, Any]:
    results: dict[str, Any] = {}
    sample_html = (
        "<html><head><title>Bench</title></head><body><nav>Nav</nav>"
        + "".join(f"<section><h2>Section {i}</h2><p>Fast Rust extraction benchmark paragraph {i} with details.</p></section>" for i in range(40))
        + "</body></html>"
    )
    t0 = time.perf_counter()
    last_md = ""
    for _ in range(20):
        _, last_md, _ = html_to_md(sample_html, "https://bench.example.org/")
    results["html_to_md_ms_avg"] = round(((time.perf_counter() - t0) * 1000.0) / 20.0, 2)
    results["html_to_md_ok"] = "Section 39" in last_md

    with tempfile.TemporaryDirectory(prefix="wsc-bench-") as td:
        try:
            hdb = Path(td) / "hishel.db"
            t1 = time.perf_counter()
            cached_http_get("https://bench.example.org/p", headers={}, send_raw=lambda h: (200, {"cache-control": "public, max-age=120"}, b"bench-body"), db_path=hdb)
            miss_ms = (time.perf_counter() - t1) * 1000.0
            t2 = time.perf_counter()
            _, _, _, meta = cached_http_get("https://bench.example.org/p", headers={}, send_raw=lambda h: (200, {"cache-control": "public, max-age=120"}, b"bench-body"), db_path=hdb)
            hit_ms = (time.perf_counter() - t2) * 1000.0
            results["hishel_cache_miss_ms"] = round(miss_ms, 2)
            results["hishel_cache_hit_ms"] = round(hit_ms, 2)
            results["hishel_cache_hit_ok"] = bool(meta.get("cache_hit"))

            ms = MemoryStore(Path(td) / "lance")
            t3 = time.perf_counter()
            ing = ms.ingest(url="https://bench.example.org/doc", title="Bench", markdown="微服务架构容器内存溢出排查完整指南 " * 25)
            results["lancedb_ingest_ms"] = round((time.perf_counter() - t3) * 1000.0, 2)
            results["lancedb_ingest_ok"] = bool(ing.get("ok")) and int(ing.get("chunks") or 0) > 0
            t4 = time.perf_counter()
            sr = ms.search("内存溢出", limit=5, rerank=False)
            results["lancedb_hybrid_search_ms"] = round((time.perf_counter() - t4) * 1000.0, 2)
            results["lancedb_hits"] = len(sr.get("results") or []) if sr.get("ok") else 0
        finally:
            close_all()

    # Every source ranks the same distinct pages, followed by a mirror of the first.
    topics = "algebra biology ceramics dance ecology farming geology history insects jazz knitting linguistics music navigation".split()
    pages = [{"title": topic, "url": f"https://ex.org/{topic}"} for topic in topics]
    mirror = {**pages[0], "url": "https://ex.org/mirror"}
    rows = {f"s{i}": [*pages, mirror] for i in range(4)}
    t5 = time.perf_counter()
    fused = fuse_and_deduplicate(rows)
    results["rrf_rensa_dedup_ms"] = round((time.perf_counter() - t5) * 1000.0, 2)
    results["rrf_unique_count"] = len(fused)

    assertions = {
        "html_to_md_ok": bool(results.get("html_to_md_ok")),
        "hishel_cache_hit_ok": bool(results.get("hishel_cache_hit_ok")),
        "lancedb_ingest_ok": bool(results.get("lancedb_ingest_ok")),
        "lancedb_hits_ok": int(results.get("lancedb_hits") or 0) > 0,
        "rrf_unique_ok": (
            [row.get("url") for row in fused] == [p["url"] for p in pages]
            and all(set(row.get("sources") or ()) == rows.keys() for row in fused)
        ),
    }
    payload = {
        "ok": all(assertions.values()),
        "schema_version": "4.2",
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "assertions": assertions,
        "metrics": results,
    }
    payload["sha256"] = hashlib.sha256(json.dumps(results, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    if write_receipt:
        try:
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            (STATUS_DIR / "bench_receipt.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return payload
