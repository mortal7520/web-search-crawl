"""Targeted regression tests for post-implementation gap remediation ('查漏补缺')."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SEARCH_ROOT = ROOT / "search" / "agent-reach"
for p in (ROOT, SEARCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from agent_reach.integrations import mcp_server as ar_mcp  # noqa: E402
from agent_reach.reading import platforms  # noqa: E402
from agent_reach.reading.platforms import Failure  # noqa: E402
from crawl import cond_cache, crawl as crawl_cli, doc_pipeline, domain_policy  # noqa: E402
from crawl.engines import c4ai_engine, http_engine  # noqa: E402
from crawl.frontier import Frontier  # noqa: E402
from crawl.models import Page  # noqa: E402
from memory import store as memory_store  # noqa: E402
from telemetry import ledger as telemetry_ledger  # noqa: E402


def test_agent_reach_mcp_research_path_containment(tmp_path: Path, monkeypatch):
    work_root = tmp_path / "work"
    mem_root = tmp_path / "mem"
    monkeypatch.setenv("WSC_OUT_ROOT", str(work_root))
    monkeypatch.setenv("WSC_MEMORY_DIR", str(mem_root))

    with pytest.raises(ValueError, match="offload_dir"):
        ar_mcp._contain_research_plan_paths({
            "schema_version": 2,
            "questions": [{"id": "q1", "text": "x"}],
            "offload_dir": str(tmp_path / "escape_work"),
        })

    with pytest.raises(ValueError, match="memory_dir"):
        ar_mcp._contain_research_plan_paths({
            "schema_version": 2,
            "questions": [{"id": "q1", "text": "x"}],
            "memory_dir": str(tmp_path / "escape_mem"),
        })

    contained = ar_mcp._contain_research_plan_paths({
        "schema_version": 2,
        "questions": [{"id": "q1", "text": "x"}],
        "offload_dir": "session_run_1",
        "memory_dir": "proj_idx",
    })
    assert Path(contained["offload_dir"]) == (work_root / "session_run_1").resolve()
    assert Path(contained["memory_dir"]) == (mem_root / "proj_idx").resolve()


def test_http_engine_fake200_challenge_not_cached_triggers_alt_tls_and_zero_warnings(tmp_path: Path, monkeypatch):
    cache_db = tmp_path / "cond.db"
    monkeypatch.setenv("WSC_COND_CACHE_DB", str(cache_db))

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/cf":
                body = (
                    b"<html><head><title>Just a moment...</title></head>"
                    b"<body>Checking your browser before accessing <script>window._cf_chl_opt={};</script></body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("ETag", '"cf-1"')
                self.end_headers()
                self.wfile.write(body)
                return
            if p == "/limit":
                self.send_response(429)
                self.send_header("Retry-After", "3")
                self.end_headers()
                return
            body = b"<html><head><title>Clean</title></head><body><article><h1>Clean</h1><p>" + (b"Healthy HTTP payload line. " * 6) + b"</p></article></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"

        # 1. Clean response emits zero CurlCffiWarning
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            ok_p = http_engine.run(f"{base}/ok", private=True, max_retries=0)
        assert ok_p.ok()
        assert not any("chunk_size is ignored" in str(w.message) for w in caught)

        # 2. Fake-200 Cloudflare challenge must NOT enter cond_cache when alt TLS declines/fails
        alt_calls = []
        monkeypatch.setattr(http_engine, "_try_alt_tls", lambda *a, **kw: alt_calls.append(a[0]) or None)
        cf_p = http_engine.run(f"{base}/cf", private=True, max_retries=0)
        assert len(alt_calls) == 1
        assert cond_cache.lookup(f"{base}/cf") is None

        # 3. Retry-After header parsed cleanly into p.meta["retry_after"]
        lim_p = http_engine.run(f"{base}/limit", private=True, max_retries=0)
        assert lim_p.status == 429
        assert lim_p.meta.get("retry_after") == 3.0

        # 4. When alt TLS bypasses fake-200 cleanly, clean result is returned and cached
        monkeypatch.setattr(
            http_engine,
            "_try_alt_tls",
            lambda u, **_kw: Page(url=u, status=200, engine="http:wreq", title="Real", markdown="# Real\n\n" + ("Clean extracted content. " * 6), text="Clean extracted content. " * 6),
        )
        bypassed = http_engine.run(f"{base}/cf", private=True, max_retries=0)
        assert bypassed.engine == "http:wreq"
        assert cond_cache.lookup(f"{base}/cf") is not None
    finally:
        cond_cache.close_connections()
        srv.shutdown()
        srv.server_close()


def test_fetch_privacy_guard_skips_private_memory_and_forwards_explicit_query(tmp_path: Path, monkeypatch):
    mem_dir = tmp_path / "mem"
    tel_db = tmp_path / "tel.db"
    monkeypatch.setenv("WSC_MEMORY_DIR", str(mem_dir))
    monkeypatch.setenv("WSC_TELEMETRY_DB", str(tel_db))
    monkeypatch.setenv("WSC_COND_CACHE_DB", str(tmp_path / "cond.db"))
    monkeypatch.setenv("WSC_AFFINITY_DB", str(tmp_path / "aff.db"))

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><head><title>Secret</title></head><body><main><p>" + (b"Private loopback internal secret text. " * 5) + b"</p></main></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # Private URL must NOT enter MemoryStore
        priv_p = crawl_cli.fetch(f"http://127.0.0.1:{srv.server_port}/priv", engine="http", private=True)
        assert priv_p.ok()
        assert memory_store.get_store().stats()["documents"] == 0

        # Public explicit c4ai forwards query and logs telemetry + MemoryStore
        seen_kw = {}

        def _fake_c4ai(u, **kw):
            seen_kw.update(kw)
            return Page(url=u, status=200, engine="c4ai", title="Pub", markdown="# Pub\n\n" + ("Public documentation benchmark guide. " * 4), text="Public documentation benchmark guide. " * 4)

        monkeypatch.setattr(c4ai_engine, "run", _fake_c4ai)
        pub_p = crawl_cli.fetch("https://docs.example.org/pub", engine="c4ai", query="benchmark guide")
        assert pub_p.ok()
        assert seen_kw.get("query") == "benchmark guide"
        assert memory_store.get_store().stats()["documents"] == 1
        assert telemetry_ledger.summarize(db_path=tel_db)["total_events"] >= 2
    finally:
        memory_store.close_stores()
        telemetry_ledger.close_connections()
        cond_cache.close_connections()
        domain_policy.close_connections()
        srv.shutdown()
        srv.server_close()


def test_cmd_crawl_recovers_from_transient_429_via_retry_after(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setenv("WSC_COND_CACHE_DB", str(tmp_path / "cond.db"))
    monkeypatch.setenv("WSC_AFFINITY_DB", str(tmp_path / "aff.db"))
    monkeypatch.setenv("WSC_TELEMETRY_DB", str(tmp_path / "tel.db"))

    hits = {"slow": 0}

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/slow":
                hits["slow"] += 1
                if hits["slow"] <= 3:
                    # Exceeds single http_engine internal retries=2 so crawl frontier backoff takes over
                    self.send_response(429)
                    self.send_header("Retry-After", "1")
                    self.end_headers()
                    return
                body = b"<html><head><title>Recovered Page</title></head><body><article><h1>Recovered</h1><p>" + (b"Successfully recovered after Retry-After backoff wait. " * 4) + b"</p></article></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        seed = f"http://127.0.0.1:{srv.server_port}/slow"
        out_dir = tmp_path / "out429"
        ns = argparse.Namespace(
            seed=seed,
            out=str(out_dir),
            depth=0,
            max_pages=3,
            concurrency=1,
            rate=0.0,
            same_domain=True,
            include=None,
            exclude=None,
            resume=False,
            fresh=True,
            ignore_robots=True,
            css=None,
            query=None,
            engine="auto",
            timeout=10,
            wait=None,
            proxy=None,
            stealth=False,
            cookie=None,
            header=None,
            private=True,
            quiet=True,
        )
        assert crawl_cli.cmd_crawl(ns) == 0
        summary = json.loads(capsys.readouterr().out)
        assert summary["pages"] == 1
        assert summary["dead"] == 0
        assert hits["slow"] >= 4
    finally:
        telemetry_ledger.close_connections()
        cond_cache.close_connections()
        domain_policy.close_connections()
        srv.shutdown()
        srv.server_close()


def test_cli_memory_and_stats_and_doc_deep_html(tmp_path: Path, capsys, monkeypatch):
    mem_dir = tmp_path / "mem"
    tel_db = tmp_path / "tel.db"
    st = memory_store.MemoryStore(mem_dir)
    try:
        st.ingest_page(Page(url="https://docs.example.org/m", status=200, title="Mem", markdown="Hybrid SQLite FTS5 vector retrieval test payload for CLI search."))
    finally:
        st.close()

    telemetry_ledger.record_event(op="fetch", domain_or_platform="docs.example.org", engine="http", total_ms=42.0, usable=True, db_path=tel_db)
    telemetry_ledger.close_connections()

    assert crawl_cli.main(["memory", "stats", "--memory-dir", str(mem_dir)]) == 0
    st_json = json.loads(capsys.readouterr().out)
    assert st_json["ok"] is True and st_json["documents"] == 1

    assert crawl_cli.main(["memory", "search", "SQLite FTS5", "--memory-dir", str(mem_dir)]) == 0
    q_json = json.loads(capsys.readouterr().out)
    assert q_json["ok"] is True and q_json["count"] == 1

    assert crawl_cli.main(["stats", "--hours", "24", "--db-path", str(tel_db)]) == 0
    t_json = json.loads(capsys.readouterr().out)
    assert t_json["ok"] is True and t_json["total_events"] == 1

    html_p = tmp_path / "table.html"
    html_p.write_text("<html><body><table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table></body></html>", encoding="utf-8")
    monkeypatch.setattr(doc_pipeline, "docling_available", lambda: True)
    monkeypatch.setattr(doc_pipeline, "_run_docling", lambda p, timeout: ("| A | B |\n|---|---|\n| 1 | 2 |", ""))
    conv = doc_pipeline.convert_document(html_p, doc_deep=True)
    assert conv["ok"] is True and conv["backend"] == "docling"


def test_exa_failure_recorded_into_bandit_telemetry(tmp_path: Path, monkeypatch):
    tel_db = tmp_path / "bandit_exa.db"
    monkeypatch.setenv("WSC_TELEMETRY_DB", str(tel_db))
    monkeypatch.setattr(platforms, "web_search", lambda *a, **kw: (_ for _ in ()).throw(Failure("rate_limited", "Exa 429")))
    monkeypatch.setattr(
        platforms,
        "_race_tier1_engines",
        lambda *a, **kw: ((0, "ddgs", [{"title": "Hit", "url": "https://example.org/hit", "snippet": "ok"}], {"provider": "ddgs"}, True), {}, False),
    )
    try:
        rows, meta = platforms._search_web_with_fallback("test query")
        assert len(rows) == 1
        assert "Fallback" in meta["engine"] or "fallback" in meta["engine"]
        stats = telemetry_ledger.engine_stats("search", db_path=tel_db)
        assert "exa" in stats and stats["exa"]["usable_rate"] == 0.0
    finally:
        telemetry_ledger.close_connections()
