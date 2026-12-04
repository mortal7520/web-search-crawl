"""Unit & integration tests for Phase 2 retrieval intelligence, dedup, reranking, bandit router, and TLS fallbacks."""

from __future__ import annotations

import json
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_reach.integrations import mcp_server
from agent_reach.reading import dedup, platforms, query_intel, rerank, router, search_registry
from crawl.engines import http_engine
from telemetry import ledger


def test_exact_stats_follow_doi_and_keep_unidentified_rows_distinct() -> None:
    rows = [
        {"url": "https://one.example/a", "doi": "10.1234/p"},
        {"html_url": "https://two.example/b", "DOI": " 10.1234/P "},
        {}, {}, {"url": "row:2"},
    ]
    out, stats = dedup.dedup_items(rows)
    assert stats == {"before": 5, "after": 4, "collapsed_exact": 1, "collapsed_near": 0}
    assert out[0]["duplicate_count"] == 1
    assert out[0]["merged_urls"] == ["https://two.example/b"]
    assert all("duplicate_count" not in row for row in rows)


def test_dedup_canonical_ports_and_ipv6() -> None:
    canonical = dedup.canonical_url_key
    assert canonical("http://www.example.org:80/path/") == canonical("https://example.org:443/path")
    assert canonical("https://[2001:db8::3]:8443/path") == "https://[2001:db8::3]:8443/path"
    assert canonical("http://example.org:8080") != canonical("https://example.org:8080")
    assert canonical("https://example.org:8080") != canonical("https://example.org/")
    assert canonical("https://example.org:nope") == "https://example.org:nope"


def test_query_intel_classification_and_bounded_decomposition() -> None:
    code_q = query_intel.classify_intent("FastAPI pydantic error handling docs")
    assert code_q["intent"] == "code_docs"
    assert code_q["has_cjk"] is False

    acad_q = query_intel.classify_intent("arXiv benchmark paper on reranking")
    assert acad_q["intent"] == "academic"

    cjk_soc = query_intel.classify_intent("知乎 高赞 小说人物塑造 实录")
    assert cjk_soc["intent"] == "chinese_social"
    assert cjk_soc["has_cjk"] is True

    parts = query_intel.decompose_query("Docling vs MinerU vs Marker vs MarkItDown", max_subqueries=3)
    assert len(parts) <= 3
    assert parts[0] == "Docling vs MinerU vs Marker vs MarkItDown"
    assert any("Docling" in p for p in parts[1:])


def test_dedup_clusters_tracking_urls_and_near_duplicate_mirrors() -> None:
    rows = [
        {
            "title": "Hybrid Retrieval Architecture Guide",
            "url": "https://random-seo-blog.example/hybrid-retrieval?utm_source=x&fbclid=123",
            "snippet": "Convex combination outperforms raw RRF when calibrated with validation sets across hybrid dense and BM25 lexical retrieval pipelines.",
        },
        {
            "title": "Hybrid Retrieval Architecture Guide",
            "url": "https://arxiv.org/abs/2210.11934",
            "snippet": "Convex combination outperforms raw RRF when calibrated with validation sets across hybrid dense and BM25 lexical retrieval pipelines!",
        },
        {
            "title": "Hybrid Retrieval Architecture Guide Copy",
            "url": "https://random-seo-blog.example/hybrid-retrieval",
            "snippet": "Duplicate tracking mirror copy.",
        },
        {
            "title": "Totally Different Topic on Browsers",
            "url": "https://playwright.dev/docs/browser-contexts",
            "snippet": "BrowserContexts isolate cookies, IndexedDB, and service workers inside a single persistent Chromium binary.",
        },
    ]
    out = dedup.deduplicate_results(rows, jaccard_threshold=0.72)
    assert len(out) == 2
    urls = [r["url"] for r in out]
    # Primary source arxiv.org wins over random-seo-blog mirror in near-dup cluster
    assert "https://arxiv.org/abs/2210.11934" in urls
    assert "https://playwright.dev/docs/browser-contexts" in urls
    primary = next(r for r in out if r["url"] == rows[1]["url"])
    assert primary["duplicate_count"] == 2
    assert set(primary["merged_urls"]) == {rows[0]["url"], rows[2]["url"]}
    assert dedup.dedup_items(rows)[1] == {"before": 4, "after": 2, "collapsed_exact": 1, "collapsed_near": 1}


def test_convex_fuse_and_local_rerank_flashrank_and_bm25_fallback() -> None:
    lists = {
        "exa": [
            {"title": "General Weather Portal", "url": "https://example.com/weather", "snippet": "Sunny forecast for tomorrow morning."},
            {"title": "Convex Combination Hybrid Search", "url": "https://arxiv.org/abs/2210.11934", "snippet": "Calibrated convex combination beats RRF on hybrid dense plus lexical retrieval."},
        ],
        "bing-cn": [
            {"title": "Convex Combination Hybrid Search", "url": "https://arxiv.org/abs/2210.11934", "snippet": "Convex combination beats RRF on hybrid retrieval."},
            {"title": "Cooking Recipes", "url": "https://example.org/recipes", "snippet": "Pasta with tomato sauce."},
        ],
    }
    fused = rerank.convex_fuse(lists, query="convex combination hybrid retrieval")
    assert fused[0]["url"] == "https://arxiv.org/abs/2210.11934"
    assert fused[0]["fusion_method"] == "convex_combination"

    bm_ranked, bm_meta = rerank.rerank_items("convex combination hybrid retrieval", fused, backend="bm25")
    assert bm_meta["reranker"] == "bm25_authority"
    assert bm_ranked[0]["url"] == "https://arxiv.org/abs/2210.11934"

    # Exercise actual FlashRank ONNX model if warmed on D:
    cache_dir = Path(r"D:\Apps\WebSearchCrawl\cache\flashrank")
    if (cache_dir / "ms-marco-MiniLM-L-12-v2").exists():
        fr_ranked, fr_meta = rerank.rerank_items(
            "convex combination hybrid retrieval",
            fused,
            backend="flashrank",
            cache_dir=cache_dir,
        )
        assert fr_meta["reranker"].startswith("flashrank:")
        assert fr_ranked[0]["url"] == "https://arxiv.org/abs/2210.11934"


def test_bandit_router_promotes_high_reward_engine_and_enforces_budget(tmp_path: Path, monkeypatch) -> None:
    tel_db = tmp_path / "tel.db"
    monkeypatch.setenv("WSC_TELEMETRY_DB", str(tel_db))
    try:
        br = router.BanditRouter(explore_eps=0.0, daily_budget_usd=0.03)
        for _ in range(5):
            br.record_outcome(platform="web", engine="exa", usable=False, total_ms=4200.0, blocked=True)
            br.record_outcome(platform="web", engine="parallel", usable=True, total_ms=210.0, returned=5)
        ranked = br.rank_engines(["exa", "parallel", "perplexity"], query="async web crawler", rng=random.Random(1))
        # Both unexplored perplexity and healthy parallel beat degraded/blocked exa
        assert ranked[-1] == "exa"
        assert br.within_paid_budget() is True

        # Exceed $0.03 budget cleanly (5*(0.004+0.001)=0.025 + 20*0.001 = $0.045 >= $0.03)
        for _ in range(20):
            br.record_outcome(platform="web", engine="parallel", usable=True, total_ms=200.0, returned=3)
        assert br.within_paid_budget() is False
    finally:
        ledger.close_connections()


def test_brave_context_and_valyu_tier0_and_search_all_convex_rerank(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRAVE_API_KEY", "dummy-brave-ctx")
    monkeypatch.setenv("VALYU_API_KEY", "dummy-valyu-key")

    class _Resp:
        def __init__(self, payload: dict) -> None:
            self._b = json.dumps(payload).encode("utf-8")

        def read(self, n: int = -1) -> bytes:
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=10.0):
        u = req.full_url
        if "/res/v1/llm/context" in u:
            assert req.headers.get("X-subscription-token") == "dummy-brave-ctx"
            return _Resp({"grounding": {"generic": [{"title": "Brave Chunk", "url": "https://docs.python.org/3/", "snippets": ["Smart chunk 1", "Smart chunk 2"]}]}})
        if "api.valyu.ai" in u:
            assert req.headers.get("X-api-key") == "dummy-valyu-key"
            return _Resp({"results": [{"title": "Valyu Paper", "url": "https://arxiv.org/abs/2506.05334v2", "content": "Search Arena empirical eval."}]})
        raise AssertionError(f"unexpected URL {u}")

    monkeypatch.setattr(platforms.urllib.request, "urlopen", fake_urlopen)
    bc_rows, bc_meta = platforms._call_paid_engine("brave-context", "dummy-brave-ctx", "python", site=None, limit=3)
    assert bc_meta["provider"] == "brave-context"
    assert "Smart chunk 1" in bc_rows[0]["snippet"]

    vy_rows, vy_meta = platforms._call_paid_engine("valyu", "dummy-valyu-key", "search arena", site=None, limit=3)
    assert vy_meta["provider"] == "valyu"
    assert vy_rows[0]["url"] == "https://arxiv.org/abs/2506.05334v2"

    # Federated search with rerank=True triggers convex_combination + minhash_simhash_dedup
    def fake_search(platform, query, **kw):
        return {
            "state": "read_ok",
            "data": [
                {"title": "Cooking Blog", "url": "https://example.org/cook", "snippet": "Bake pie"},
                {"title": "Convex Combination Rerank", "url": "https://arxiv.org/abs/2210.11934", "snippet": "Convex combination beats RRF."},
            ],
        }

    with patch.object(platforms, "_search", side_effect=fake_search):
        fed = platforms.search_all("convex combination rerank", platforms=["web", "papers"], rerank=True)
        assert fed["state"] == "read_ok"
        assert "convex_combination" in fed["fusion"]
        assert fed["data"][0]["url"] == "https://arxiv.org/abs/2210.11934"
    assert len(mcp_server._PUBLIC_TOOLS) == 6  # + research = 7 tools exact


def test_wreq_and_impit_tls_engines_fetch_and_block_ssrf() -> None:
    class _Srv(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redir-loopback":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9999/secret")
                self.end_headers()
                return
            body = b"<html><body><article><h1>TLS Engine OK</h1><p>" + (b"Impersonated client paragraph content. " * 6) + b"</p></article></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            return

    srv = HTTPServer(("127.0.0.1", 0), _Srv)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        u = f"http://127.0.0.1:{srv.server_port}/ok"
        p_wreq = http_engine.run(u, private=True, tls_backend="wreq")
        assert p_wreq.ok() and p_wreq.engine == "http:wreq"

        p_impit = http_engine.run(u, private=True, tls_backend="impit")
        assert p_impit.ok() and p_impit.engine == "http:impit"

        # SSRF blocked on loopback without private=True
        for bk in ("wreq", "impit"):
            p_blk = http_engine.run(u, private=False, tls_backend=bk)
            assert not p_blk.ok()
            assert "network_policy_rejected" in p_blk.error
    finally:
        srv.shutdown()
        srv.server_close()
