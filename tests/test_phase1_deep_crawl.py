"""Unit & integration tests for Phase 1 deep-crawl upgrades."""

from __future__ import annotations

import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from core.net_guard import NetGuardError
from crawl import cond_cache, crawl as C, domain_policy, hydration, models
from telemetry import ledger


def test_query_pruning_retains_heading_context_and_fills_in_document_order() -> None:
    blocks = ["lead", "# earlier", "prefix", "# later", "一 apple 二", "apple", "padding " * 200]
    md = "\n\n".join(blocks)
    prune = models._query_bm25_prune_markdown
    # CJK bigrams span punctuation and intervening non-CJK text, as in the indexer.
    assert prune(md, "一二", min_keep_chars=0) == "\n\n".join(blocks[i] for i in (0, 3, 4))
    assert prune(md, "apple", min_keep_chars=27) == "\n\n".join(blocks[i] for i in (0, 1, 3, 4, 5))
    assert prune(md, "apples", min_keep_chars=6) == "\n\n".join(blocks[:2])
    assert prune(md, "x") == md.strip()
    assert prune(md, "apple", min_keep_chars=len(md) + 1) == md.strip()


@pytest.mark.parametrize("url", ["http://[", "http:///empty", "https://example.org:oops/a", "http://example.org:65536"])
def test_invalid_link_is_skipped_without_losing_following_links(url: str) -> None:
    assert models.normalize_url(url, "https://docs.example.org/") == ""
    html = f'<a href="{url}">broken</a><a href="#self">Top</a><a href="/next#top">Next</a>'
    expected = ["https://docs.example.org/next"]
    assert models.extract_links(html, "https://docs.example.org/") == expected
    with patch.dict("sys.modules", {"selectolax.lexbor": None}):
        assert models.extract_links(html, "https://docs.example.org/") == expected


def test_to_markdown_rejects_bloated_markdownify_regression() -> None:
    nav = "<nav>" + " ".join(f"<a href='/n{i}'>MenuLink{i}</a>" for i in range(60)) + "</nav>"
    footer = "<footer>Privacy Terms Cookie Settings Copyright 2026</footer>"
    body = "<article><h1>Focused Architecture</h1>" + (
        "<p>Clean engineering paragraph discussing protocol parsing and context budgets cleanly. </p>" * 4
    ) + "</article>"
    html = f"<html><body>{nav}{body}{footer}</body></html>"
    md, txt = models.to_markdown(html, "https://example.com/a")
    assert "Focused Architecture" in md
    assert "MenuLink15" not in md
    assert "MenuLink15" not in txt
    f1_res = models.compute_shingle_f1(
        md,
        "Focused Architecture " + ("Clean engineering paragraph discussing protocol parsing and context budgets cleanly. " * 4),
    )
    assert f1_res["f1"] >= 0.80
    assert f1_res["boilerplate_ratio"] <= 0.15


def test_hydration_extracts_next_data_and_rsc_flight() -> None:
    next_html = (
        "<html><body><div id='__next'></div><script id='__NEXT_DATA__' type='application/json'>"
        + json.dumps({
            "props": {
                "pageProps": {
                    "headline": "Hydration Without Browser Spinup",
                    "articleBody": "Extracting Next.js pageProps directly recovers clean structured documentation without launching Playwright.",
                }
            }
        })
        + "</script></body></html>"
    )
    md, txt, kind = hydration.extract_hydration_markdown(next_html, min_chars=60)
    assert kind == "next_data"
    assert "Hydration Without Browser Spinup" in md
    assert "without launching Playwright" in txt

    payload = '1:["$","div",null,{"headline":"React Server Flight","body":"React 19 streams serialized UI component trees via __next_f.push rather than static HTML containers."}]\n'
    rsc_html = f"<html><body><div id='root'></div><script>self.__next_f.push([1,{json.dumps(payload)}])</script></body></html>"
    r_md, r_txt, r_kind = hydration.extract_hydration_markdown(rsc_html, min_chars=60)
    assert r_kind == "rsc_flight"
    assert "React 19 streams serialized UI component trees" in r_txt
    assert "React Server Flight" in r_md


def test_cond_cache_304_and_auth_bypass(tmp_path: Path, monkeypatch) -> None:
    cache_db = tmp_path / "cond.db"
    monkeypatch.setenv("WSC_COND_CACHE_DB", str(cache_db))

    class _Srv(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/auth":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("ETag", '"secret-etag"')
                self.end_headers()
                self.wfile.write(b"<html><body><article><p>Authenticated user profile content long enough to pass markdown check cleanly.</p></article></body></html>")
                return
            if self.headers.get("If-None-Match") == '"v1"':
                self.send_response(304)
                self.send_header("ETag", '"v1"')
                self.end_headers()
                return
            body = b"<html><body><article><h1>Doc</h1><p>" + (b"Public specification paragraph. " * 6) + b"</p></article></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("ETag", '"v1"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _Srv)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        from crawl.engines import http_engine

        u_pub = f"http://127.0.0.1:{srv.server_port}/pub"
        p1 = http_engine.run(u_pub, private=True)
        assert p1.ok() and p1.meta.get("etag") == '"v1"'

        # Expire TTL manually to force 304 revalidation
        conn = cond_cache._connect(cache_db)
        conn.execute("UPDATE cond_cache SET fetched_at = fetched_at - 99999")
        p2 = http_engine.run(u_pub, private=True)
        assert p2.ok() and p2.meta.get("cache_hit") == "304_not_modified"

        # Authenticated request MUST bypass cache cleanly
        u_auth = f"http://127.0.0.1:{srv.server_port}/auth"
        p_auth = http_engine.run(u_auth, cookies="session=xyz", private=True)
        assert p_auth.ok()
        assert cond_cache.lookup(u_auth) is None
    finally:
        cond_cache.close_connections()
        srv.shutdown()
        srv.server_close()


def test_domain_affinity_promotion_and_explore(tmp_path: Path, monkeypatch) -> None:
    aff_db = tmp_path / "aff.db"
    monkeypatch.setenv("WSC_AFFINITY_DB", str(aff_db))
    try:
        u = "https://spa-target.example/page"
        assert domain_policy.choose_tier(u)[0] == "http"
        next_t = domain_policy.record_outcome(u, "http", ok=False, js_only=True, latency_ms=50.0)
        assert next_t == "pool"
        domain_policy.record_outcome(u, "pool", ok=True, latency_ms=220.0)
        assert domain_policy.choose_tier(u, explore_prob=0.0)[0] == "pool"
        # 100% explore probe occasionally tests cheaper 'http' tier
        tier_probe, is_probe = domain_policy.choose_tier(u, explore_prob=1.0, rng=random.Random(1))
        assert tier_probe == "http" and is_probe is True
        # Challenged HTTP escalates to scrapling
        u_waf = "https://waf-target.example/page"
        assert domain_policy.record_outcome(u_waf, "http", ok=False, challenged=True) == "scrapling"
    finally:
        domain_policy.close_connections()


def test_fetch_auto_skips_http_via_domain_affinity_and_logs_telemetry(tmp_path: Path, monkeypatch) -> None:
    tel_db = tmp_path / "tel.db"
    aff_db = tmp_path / "aff.db"
    cache_db = tmp_path / "cache.db"
    monkeypatch.setenv("WSC_TELEMETRY_DB", str(tel_db))
    monkeypatch.setenv("WSC_AFFINITY_DB", str(aff_db))
    monkeypatch.setenv("WSC_COND_CACHE_DB", str(cache_db))

    try:
        u = "https://react-portal.example/docs"
        domain_policy.record_outcome(u, "http", ok=False, js_only=True, latency_ms=40.0)

        called: list[str] = []

        def _fake_http(*args, **kwargs):
            called.append("http")
            return models.Page(url=u, status=200, engine="http")

        def _fake_pool(*args, **kwargs):
            called.append("pool")
            return models.Page(
                url=u,
                status=200,
                engine="pool",
                markdown="# React Portal\n\nRendered SPA documentation content cleanly extracted.",
                text="React Portal Rendered SPA documentation content cleanly extracted.",
            )

        with patch.object(C.http_engine, "run", side_effect=_fake_http), patch.object(
            C.pool_engine, "run", side_effect=_fake_pool
        ), patch("crawl.domain_policy.choose_tier", return_value=("pool", False)):
            res = C.fetch(u, engine="auto", use_cache=False)

        assert res.ok()
        assert called == ["pool"]
        summary = ledger.summarize(window_hours=1.0)
        assert summary["total_events"] == 1
        assert summary["by_engine"]["fetch:pool"]["usable_rate"] == 1.0
    finally:
        ledger.close_connections()
        domain_policy.close_connections()
        cond_cache.close_connections()


def test_patchright_pool_rejects_ssrf_and_reaps_cleanly() -> None:
    from browser.pool import PatchrightPool

    pool = PatchrightPool(idle_ttl_sec=2.0, max_contexts=2)
    try:
        p_priv = pool.fetch_page("http://127.0.0.1:9999/secret")
        assert not p_priv.ok()
        assert "network_policy_rejected" in p_priv.error
        p_meta = pool.fetch_page("http://169.254.169.254/latest/meta-data/")
        assert not p_meta.ok()
    finally:
        pool.shutdown()


def test_golden_eval_harness_passes() -> None:
    from evals.run_evals import run_all

    rep = run_all()
    assert rep["ok"] is True
    assert rep["phases"]["phase1_extraction_hydration"]["mean_extraction_f1"] >= 0.80
    assert rep["phases"]["phase1_extraction_hydration"]["mean_boilerplate_ratio"] <= 0.25
    assert rep["phases"]["phase1_cache_and_affinity"]["server_hits"] == {"full": 1, "304": 1}


def test_cache_expiry_refresh_and_retention(tmp_path):
    path = tmp_path / "cache.db"
    page = models.Page(url="https://example.org/doc", engine="http", status=200, text="fixture")
    try:
        assert cond_cache.store(page, etag='"old"', db_path=path, ttl_sec=0, now=100)["stored"]
        lookup = cond_cache.lookup(page.url, db_path=path, now=100)
        assert not lookup["fresh"] and lookup["page"].meta["cache_hits"] == 0
        refreshed = cond_cache.touch_not_modified(page.url, db_path=path, now=120, etag='"new"')
        assert refreshed.meta["fetched_at"] == 120 and refreshed.meta["cache_hits"] == 1
        assert refreshed.meta["etag"] == '"new"'
        assert not cond_cache.lookup(page.url, db_path=path, now=121)["fresh"]
        page.url += "/ephemeral"
        page.meta["content_signals"] = {"allow_persistent_storage": False}
        assert not cond_cache.store(page, db_path=path)["stored"]
        assert cond_cache.lookup(page.url, db_path=path) is None
    finally:
        cond_cache.close_connections()
