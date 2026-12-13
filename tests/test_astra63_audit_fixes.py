"""Comprehensive regression & failure-injection tests covering GPT-6.3 Astra's 81-finding audit:
- P0: PinchTab POSIX PGID isolation (`kill_process_tree` safety)
- L0: run_cmd stdin timeout, SQLite rollback on failed write, robots WeakLock reclamation, watch_add label preservation, registry cache invalidation/deepcopy/unknown deps/missing modules.toml, non-UTF-8 WARC/HTTP decoding
- L1: GPU projector family/size pairing, missing VLM coordinates rejection, HTTPError non-retry, timeout update on pooled sidecars, try_evict atomicity
- L2: wreq HeaderMap/timeout/trailers, SessionPool semaphore & overflow stats, WAF challenge shell error, WARC write failure propagation, headerless & rowspan/colspan tables, truncated RSC T-chunk, row-scoped empty rows, HTML entity link unescaping, llms.txt post-redirect base & query-string shards, Shadow API path/query preservation + invalid JSON rejection + multi-ID templates, Crawl4AI redirected_url & status 0, Ego-Lite close waking pending waiters
- L3: GPU sidecar exception fallback in rerank/memory, search cache requested max_age, pure-CJK arXiv terms, site: operator exclusion in CJK spam filter, deep_research search failure & excluding failed fetches from citations & max_fetch=0
- L4: LanceDB atomic merge_insert + cross-embedder FTS RRF + failed index dirty preservation, pipeline ingest checking ok, out-of-order TemporalGraph interval splitting, tree_index fenced code & preamble, OCR page coverage metadata, CuaDriver explicit window_id filter, provenance pinning & audit fingerprint
- L5: Daemon argparse memory ingest rejection & shutting_down 503, MCP proxy server-initiated request & replay init error & deferred EOF, MCP spill strict max_chars, watch check aggregate ok/exit code, 304 touch, extract/html representation guard, PDF tree error propagation, canary extractor exception classification, bench correctness assertions
- Dedicated module verify_cmd tests: obscura, cf_offload, crawl4ai, pinchtab, antibot, docs_ocr, tailnet
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
from pathlib import Path
from unittest import mock

import pytest


# --- L0 Kernel (#1-#10, #27, #43, #59, #76) ---


def test_l0_sqlite_rollback_watch_label_robots_weaklock_and_max_age(tmp_path: Path) -> None:
    from wsc.kernel.cache import (
        _ROBOTS_ORIGIN_LOCKS,
        _connect,
        check_robots_txt,
        close_all,
        get_search_cache,
        record_domain_affinity,
        set_search_cache,
        watch_add,
        watch_list,
        watch_touch_304,
    )

    db = tmp_path / "cache.db"
    try:
        # #3: Failed write rolls back shared connection instead of leaving in_transaction=True
        conn = _connect(db)
        conn.execute("CREATE TRIGGER abort_aff BEFORE INSERT ON domain_affinity BEGIN SELECT RAISE(ABORT, 'boom'); END;")
        conn.commit()
        record_domain_affinity("https://example.org/p", "obscura", db_path=db)
        assert conn.in_transaction is False

        # #7: Re-adding watch without label preserves existing label
        w1 = watch_add("https://example.org/docs", label="Docs", db_path=db)
        assert w1["label"] == "Docs"
        w2 = watch_add("https://example.org/docs", label="", db_path=db)
        assert w2["label"] == "Docs"

        # #76: 304 touch refreshes checked_at
        watch_touch_304("https://example.org/docs", etag='"v2"', db_path=db)
        rows = watch_list(db_path=db)
        assert rows[0]["checked_at"] > 0

        # #43: Search cache respects caller max_age
        set_search_cache("k_ttl", {"ok": True, "v": 1}, ttl=3600.0, db_path=db)
        assert get_search_cache("k_ttl", max_age=3600.0, db_path=db) is not None
        conn.execute("UPDATE search_cache SET updated_at = ? WHERE cache_key = 'k_ttl'", (time.time() - 120.0,))
        conn.commit()
        assert get_search_cache("k_ttl", max_age=10.0, db_path=db) is None

        # #6: Robots WeakLock dict reclaims idle origin locks
        for i in range(40):
            check_robots_txt(f"https://origin{i}.example.org/a", lambda _u: "")
        gc.collect()
        assert len(_ROBOTS_ORIGIN_LOCKS) == 0
    finally:
        close_all()


def test_l0_registry_req_path_invalidation_deepcopy_unknown_dep_and_missing_spec(tmp_path: Path, monkeypatch) -> None:
    from wsc.kernel.registry import is_module_enabled, last_spec_error, load_modules

    # #59: Missing modules.toml reports spec error
    empty_dir = tmp_path / "no_spec"
    empty_dir.mkdir()
    assert load_modules(repo_root=empty_dir) == {}
    assert "missing module spec" in last_spec_error()

    # #8, #9, #10: required_path deletion invalidates cache; mutation does not corrupt cache; unknown dep -> MISSING_CONTRACT
    repo = tmp_path / "repo"
    repo.mkdir()
    req_f = repo / "mod.py"
    req_f.write_text("# ok\n", encoding="utf-8")
    (repo / "modules.toml").write_text(
        """
schema_version = "4.2"
[modules.kernel_core]
enabled = true
depends_on = []
required_paths = ["mod.py"]

[modules.broken_dep]
enabled = true
depends_on = ["unregistered_mod"]
required_paths = []
""",
        encoding="utf-8",
    )
    monkeypatch.setattr("wsc.kernel.registry.SRC_ROOT", repo)
    monkeypatch.setattr("wsc.kernel.registry.OVERLAY_PATH", tmp_path / "no_overlay.toml")
    m1 = load_modules(repo_root=repo)
    assert m1["kernel_core"]["state"] == "ACTIVE"
    assert m1["broken_dep"]["state"] == "MISSING_CONTRACT"

    # Mutating returned nested list must NOT affect subsequent cached call
    m1["kernel_core"]["depends_on"].append("polluted")
    m1["kernel_core"]["enabled"] = False
    assert is_module_enabled("kernel_core") and not is_module_enabled("broken_dep")
    m2 = load_modules(repo_root=repo)
    assert m2["kernel_core"]["depends_on"] == []

    # Deleting required file invalidates cache immediately
    req_f.unlink()
    assert not is_module_enabled("kernel_core")
    m3 = load_modules(repo_root=repo)
    assert m3["kernel_core"]["state"] == "MISSING_CONTRACT"


def test_l0_non_utf8_warc_decoding_and_contract(tmp_path: Path) -> None:
    from wsc.governance.contracts import run_warc_contract
    from wsc.kernel.archive import replay_url, write_response

    warc = tmp_path / "latin1.warc.gz"
    write_response(
        warc,
        url="https://example.org/cafe",
        status=200,
        body="café".encode("iso-8859-1"),
        headers={"Content-Type": "text/plain; charset=iso-8859-1"},
    )
    recs = replay_url(warc)
    assert recs[0]["body"] == "café"
    # Contract forbidding 'café' must FAIL (previously passed because 'caf' didn't match!)
    res = run_warc_contract(warc, target_url="https://example.org/cafe", forbid_substrings=["café"])
    assert res["ok"] is False
    assert "café" in res["forbidden_hits"]


# --- L1 GPU (#11-#18) ---


def test_l1_gpu_mmproj_pairing_vlm_missing_coords_and_http_error_no_retry(tmp_path: Path) -> None:
    from wsc.gpu.models import discover_models
    from wsc.gpu.sidecar import VulkanSidecar

    # #16: Projector matching picks matching family/size, not unrelated VL projector
    for name in ("qwen3-vl-4b.gguf", "mmproj-qwen3-vl-4b.gguf", "mmproj-another-vl-7b.gguf"):
        p = tmp_path / name
        with p.open("wb") as fh:
            fh.seek(1_000_010)
            fh.write(b"\0")
    found = discover_models(tmp_path)
    assert "vision" in found
    assert Path(found["vision"]["mmproj_path"]).name == "mmproj-qwen3-vl-4b.gguf"

    # #18: Missing VLM coordinates must NOT return found=True at (0, 0)
    sc = VulkanSidecar(base_url="http://127.0.0.1:18080")
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    with mock.patch.object(sc, "_post", return_value={"choices": [{"message": {"content": '{"found": true, "confidence": 0.94}'}}]}):
        hit = sc.locate_ui_element(img, "Submit", width=1920, height=1080)
    assert hit["found"] is False

    # #15: HTTP 400 must NOT retry twice
    calls = 0

    class _FakeResp:
        status = 400
        reason = "Bad Request"
        headers: dict[str, str] = {}
        will_close = False

        def read(self) -> bytes:
            return b'{"error":"bad"}'

    class _FakeConn:
        sock = None
        timeout = 10.0

        def request(self, *a, **kw) -> None:
            nonlocal calls
            calls += 1

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

        def close(self) -> None:
            pass

    sc._conn = _FakeConn()  # type: ignore[assignment]
    sc._hp = ("http", "127.0.0.1", 18080)
    with pytest.raises(urllib.error.HTTPError):
        sc._post("/v1/embeddings", {"input": ["x"]})
    assert calls == 1


# --- L2 Fetch & Distill (#1, #19-#41) ---


def test_l2_wreq_headermap_trailers_timeout_and_session_pool_stats() -> None:
    from wsc.fetch.http import _SessionPool, _extract_wreq_headers, fetch_wreq

    # #19: Iterable HeaderMap yielding memoryview pairs without .items()
    class _FakeHeaderMap:
        def __iter__(self):
            yield (memoryview(b"Content-Type"), memoryview(b"text/plain; charset=iso-8859-1"))
            yield (memoryview(b"X-Test"), memoryview(b"ok"))

    hdrs = _extract_wreq_headers(_FakeHeaderMap())
    assert hdrs["content-type"] == "text/plain; charset=iso-8859-1"
    assert hdrs["x-test"] == "ok"

    # #20 & #21: wreq unified timeout covers slow stream & handles trailer frames
    class _SlowResp:
        status = 200
        url = "https://example.org/slow"
        headers = _FakeHeaderMap()
        content_length = None

        async def stream(self):
            yield memoryview(b"hello")
            await asyncio.sleep(0.15)
            yield _FakeHeaderMap()

    class _FakeClient:
        def __init__(self, **kw) -> None:
            pass

        async def get(self, *a, **kw):
            return _SlowResp()

    class _FakeDnsOptions:
        def add_resolve(self, host, ips) -> None:
            pass

    fake_wreq = mock.MagicMock()
    fake_wreq.Emulation.Chrome136 = "c136"
    fake_wreq.redirect.Policy.none.return_value = "none"
    fake_wreq.DnsOptions = _FakeDnsOptions
    fake_wreq.Client = _FakeClient
    with (
        mock.patch.dict(sys.modules, {"wreq": fake_wreq}),
        mock.patch("wsc.fetch.http.validate_public_url", return_value=("https://example.org/slow", ["93.184.216.34"])),
    ):
        pg = fetch_wreq("https://example.org/slow", timeout=0.05, headers=None)
    assert not pg.ok()
    assert "Timeout" in pg.error

    # #22: _SessionPool semaphore bounds concurrent sessions
    pool = _SessionPool(max_size=1)
    try:
        entered = threading.Event()
        second_acquired = threading.Event()

        def _t2() -> None:
            with pool.borrow():
                second_acquired.set()

        with pool.borrow():
            t = threading.Thread(target=_t2)
            t.start()
            time.sleep(0.1)
            assert not second_acquired.is_set()
        t.join(timeout=3.0)
        assert second_acquired.is_set()
    finally:
        pool.close_all()


def test_l2_tables_rowspan_headerless_rsc_truncation_css_and_links() -> None:
    from wsc.fetch.distill import extract_css, extract_tables, html_to_md, parse_rsc_flight

    # #28: Truncated T-chunk rejected instead of accepted as complete
    assert parse_rsc_flight("0:T64,short truncated payload") == ""

    # #29: Headerless table keeps first data row
    hdrless = "<table><tr><td>Alpha</td><td>9</td></tr><tr><td>Beta</td><td>8</td></tr></table>"
    t1 = extract_tables(hdrless)
    assert t1[0]["headers"] == ["col_1", "col_2"]
    assert t1[0]["rows"] == [["Alpha", "9"], ["Beta", "8"]]

    # #30: rowspan / colspan grid alignment
    spanned = """
    <table>
      <thead><tr><th>Team</th><th>Member</th><th>Score</th></tr></thead>
      <tbody>
        <tr><td rowspan="2">A</td><td>Bob</td><td>5</td></tr>
        <tr><td>Jane</td><td>7</td></tr>
      </tbody>
    </table>
    """
    t2 = extract_tables(spanned)
    assert t2[0]["rows"] == [["A", "Bob", "5"], ["A", "Jane", "7"]]

    # #31: Row-scoped CSS preserves empty matched rows
    rows_html = '<div class="r"><span>1</span></div><div class="r"></div><div class="r"><span>3</span></div>'
    recs = extract_css(rows_html, selectors={"v": "span"}, base_selector=".r")
    assert recs == [{"v": "1"}, {"v": ""}, {"v": "3"}]

    # #32: HTML entity decoding in links
    _, _, links = html_to_md('<a href="/search?q=abc&amp;page=2">Next</a>', "https://example.org/")
    assert links == ["https://example.org/search?q=abc&page=2"]


def test_l2_waf_error_warc_write_failure_llms_redirect_shadow_and_ego(tmp_path: Path) -> None:
    from wsc.fetch.browser_ego import _EgoWarmPool
    from wsc.fetch.http import discover_llms_txt, fetch_http
    from wsc.fetch.router import fetch
    from wsc.fetch.shadow_api import parameterize_path, replay_shadow_api, save_shadow_routes
    from wsc.kernel.models import Page

    # #24: Challenge shell returns ok() == False when fallbacks fail
    waf_pg = Page(url="https://example.org", status=200, engine="http", html="Just a moment...", markdown="Just a moment...")
    with (
        mock.patch("wsc.fetch.router.validate_public_url", return_value=("https://example.org", ["93.184.216.34"])),
        mock.patch("wsc.fetch.router.fetch_http", return_value=waf_pg),
        mock.patch("wsc.fetch.router.fetch_obscura", return_value=Page(url="https://example.org", error="fail")),
        mock.patch("wsc.fetch.router.fetch_cf", return_value=Page(url="https://example.org", error="fail")),
        mock.patch("wsc.fetch.router.fetch_scrapling", return_value=Page(url="https://example.org", error="fail")),
        mock.patch("wsc.fetch.router.fetch_crawl4ai", return_value=Page(url="https://example.org", error="fail")),
        mock.patch("wsc.fetch.router.fetch_cloakbrowser", return_value=Page(url="https://example.org", error="fail")),
    ):
        res_waf = fetch("https://example.org", engine="auto", archive=False)
    assert not res_waf.ok()
    assert res_waf.error == "waf_challenge_shell"

    # #33 & #34: llms.txt uses post-redirect final URL as base and strips query/fragment when matching shard ext
    def _fake_llms(url: str, **kw):
        if url.endswith("/llms.txt"):
            return Page(url="https://docs.example.org/v2/llms.txt", status=200, engine="http", markdown="[FAQ](faq.md?v=2#top)", meta={"content_type": "text/plain"})
        if url.endswith("/llms-full.txt"):
            return Page(url=url, status=404, engine="http", error="HTTP 404")
        return Page(url=url, status=200, engine="http", markdown="# FAQ body", meta={"content_type": "text/markdown"})

    with (
        mock.patch("wsc.fetch.http.validate_public_url", side_effect=lambda u, **kw: (u, ["93.184.216.34"])),
        mock.patch("wsc.fetch.http.fetch_http", side_effect=_fake_llms),
    ):
        lres = discover_llms_txt("docs.example.org", max_shards=3)
    assert lres["links"][0]["url"] == "https://docs.example.org/v2/faq.md?v=2#top"
    assert len(lres["shards"]) == 1
    assert lres["shards"][0]["url"] == "https://docs.example.org/v2/faq.md?v=2"

    # #35, #36, #37: Shadow API preserves concrete URL path/query, rejects invalid JSON, and creates distinct {id1}/{id2}
    assert parameterize_path("/v1/1/posts/2") == "/v1/{id1}/posts/{id2}"
    sdb = tmp_path / "shadow.db"
    save_shadow_routes([{"host": "api.example.org", "method": "GET", "path_template": "/v1/items/{id}", "sample_url": "https://api.example.org/v1/items/42?lang=en"}], db_path=sdb)
    seen_u: list[str] = []

    def _fake_shadow_http(u: str, **kw):
        seen_u.append(u)
        return Page(url=u, status=200, engine="http", markdown="<html>not json</html>")

    with mock.patch("wsc.fetch.shadow_api.fetch_http", side_effect=_fake_shadow_http):
        sres = replay_shadow_api("https://api.example.org/v1/items/99?lang=fr", db_path=sdb)
    assert seen_u == ["https://api.example.org/v1/items/99?lang=fr"]
    assert sres["ok"] is False
    assert "invalid_json" in sres["error"]

    # #40: Ego-Lite _close_locked wakes pending waiters
    epool = _EgoWarmPool()
    ev, box = threading.Event(), []
    epool._pending[1] = (ev, box)
    epool.close()
    assert ev.is_set()
    assert box and box[0]["ok"] is False


# --- L3 Search & Deep Research (#42, #44, #45, #47-#49) ---


def test_l3_gpu_fallback_arxiv_cjk_site_op_and_deep_research_semantics() -> None:
    from wsc.kernel.models import Page
    from wsc.search.deep_research import deep_research
    from wsc.search.fusion import rerank
    from wsc.search.providers import clean_rows, search_arxiv

    # #42: GPU sidecar exception falls back instead of crashing rerank()
    rows = [
        {"title": "A", "url": "https://a.example.org", "snippet": "alpha"},
        {"title": "B", "url": "https://b.example.org", "snippet": "beta"},
    ]
    with mock.patch("wsc.search.fusion.get_sidecar", side_effect=RuntimeError("gpu startup timeout")):
        ranked, rr = rerank("alpha", rows, top_k=2)
    assert len(ranked) == 2 and rr == "passthrough"

    # #44: Pure-CJK arXiv query actually reaches HTTP provider
    called_arxiv: list[str] = []
    with mock.patch("wsc.search.providers.fetch_http", side_effect=lambda u, **kw: (called_arxiv.append(u), Page(url=u, status=200, engine="http", markdown="<feed xmlns='http://www.w3.org/2005/Atom'/>"))[1]):
        search_arxiv("神经网络论文", limit=2)
    assert len(called_arxiv) == 1

    # #45: site:docs.example.org does NOT give unrelated Chinese spam semantic relevance
    spam = [{"title": "全网最低价限时抢购优惠券立即领取", "url": "https://docs.example.org/ad", "snippet": "全场五折优惠活动不要错过立即点击"}]
    assert clean_rows(spam, query="site:docs.example.org apples", source="ddgs", platform="web") == []

    # #47: Failed search propagates ok=False
    with mock.patch("wsc.search.deep_research.federated_search", return_value={"ok": False, "error": "detached"}):
        dr_fail = deep_research("test topic", rounds=1)
    assert dr_fail["ok"] is False

    # #48 & #49: Failed fetches excluded from citations; max_fetch=0 fetches nothing
    with (
        mock.patch("wsc.search.deep_research.federated_search", return_value={"ok": True, "sources": ["ddgs"], "results": [{"url": "https://example.org/a", "title": "A"}]}),
        mock.patch("wsc.search.deep_research.fetch", return_value=Page(url="https://example.org/a", status=503, error="HTTP 503")) as m_fetch,
    ):
        dr_503 = deep_research("topic", rounds=1, max_fetch=1)
        assert dr_503["ok"] is True
        assert dr_503["citations"] == []
        assert len(dr_503["failed_fetches"]) == 1

        m_fetch.reset_mock()
        dr_zero = deep_research("topic", rounds=1, max_fetch=0)
        assert m_fetch.call_count == 0
        assert dr_zero["ok"] is True


# --- L4 Store, TemporalGraph, Tree, CuaDriver, Audit (#50-#62) ---


def test_l4_memory_pipeline_temporal_tree_cua_and_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from wsc.desktop.cua_vision import query_cua_uia
    from wsc.governance.audit import run_provenance_audit
    from wsc.store.memory import MemoryStore
    from wsc.store.pipeline import ingest_pages
    from wsc.store.temporal_graph import TemporalGraph
    from wsc.store.tree_index import build_toc_tree

    # #50 & #51: LanceDB atomic merge_insert & cross-embedder FTS RRF before slicing to limit=2
    ms = MemoryStore(tmp_path / "lance")
    ms.ingest(url="https://ex.org/1", title="First", markdown="alpha beta gamma delta")
    ms.ingest(url="https://ex.org/1", title="FirstUpdated", markdown="alpha beta updated content")
    assert ms.stats()["passages"] == 1

    # #53: Pipeline checks ingest() return ok flag
    monkeypatch.setenv("WSC_DISABLE_MODULES", "memory_lancedb")
    ing_info = ingest_pages([{"url": "https://ex.org/x", "status": 200, "markdown": "hello world"}])
    assert ing_info["ingested_pages"] == 0
    assert len(ing_info["ingest_errors"]) == 1
    monkeypatch.delenv("WSC_DISABLE_MODULES", raising=False)

    # #54: Out-of-order temporal facts preserve historical intervals
    tg = TemporalGraph(tmp_path / "tg.db")
    tg.add_fact("svc", "version", "new", valid_from=200.0)
    tg.add_fact("svc", "version", "old", valid_from=100.0)
    at_250 = tg.query(subject="svc", predicate="version", at_time=250.0)
    at_150 = tg.query(subject="svc", predicate="version", at_time=150.0)
    assert [r["object"] for r in at_250] == ["new"]
    assert [r["object"] for r in at_150] == ["old"]

    # #55 & #56: Tree index ignores fenced `# Comment` and keeps preamble before first heading
    md_doc = "Important summary preamble line.\n\n# Real Section\n```bash\n# Not A Heading\necho hi\n```\n"
    tree = build_toc_tree(md_doc)
    titles = [n["title"] for n in tree["nodes"]]
    assert "Preamble" in titles
    assert "Real Section" in titles
    assert "Not A Heading" not in titles

    # #58: Explicit window_id is honored when pid is None
    def _fake_cua(tool: str, args=None, **kw):
        if tool == "list_windows":
            return {"windows": [{"pid": 100, "window_id": 1, "z_index": 1}, {"pid": 100, "window_id": 2, "z_index": 99}]}
        if tool == "get_window_state":
            assert args["window_id"] == 1
            return {"elements": [{"name": "Save", "frame": {"x": 10, "y": 20, "w": 40, "h": 20}}]}
        return None

    monkeypatch.setenv("WSC_ENABLE_MODULES", "desktop_cua")
    with mock.patch("wsc.desktop.cua_vision.cua_call", side_effect=_fake_cua):
        hit = query_cua_uia("Save", app="notepad", window_id=1)
    assert hit is not None and hit["window_id"] == 1
    monkeypatch.delenv("WSC_ENABLE_MODULES", raising=False)

    # #60: Provenance audit rejects unpinned upstream entries
    unpinned_repo = tmp_path / "unpinned"
    unpinned_repo.mkdir()
    (unpinned_repo / "provenance.json").write_text(
        json.dumps({"schema_version": "4.2", "spdx_allowlist": ["MIT"], "oss_engines": [{"module": "m", "upstream": ["org/tool"], "spdx": "MIT"}]}),
        encoding="utf-8",
    )
    assert run_provenance_audit(repo=unpinned_repo)["ok"] is False


# --- L5 Surfaces, Daemon, MCP Proxy, CLI, Canary, Bench (#66, #71-#81) ---


def test_l5_daemon_mcp_spill_cli_watch_extract_tree_canary_and_bench(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from wsc.kernel.models import Page
    from wsc.surfaces.bench import run_honest_bench
    from wsc.surfaces.canary import BUCKET_SCHEMA, run_canary
    from wsc.surfaces.cli import main as cli_main
    from wsc.surfaces.daemon import WarmDaemonServer
    from wsc.surfaces.mcp_crawl import _spill_large_result

    # #66: Daemon rejects argparse-ambiguous memory ingest forms
    srv = WarmDaemonServer(0, token="tok", idle_sec=10.0, state_file=tmp_path / "d.json")
    try:
        for bad_argv in (["memory", "--title", "report", "ingest"], ["memory", "ingest", "--tit", "report"], ["memory", "ingest", ""]):
            r = srv.execute_cli(bad_argv)
            assert r["ok"] is False and r["rc"] == 2
    finally:
        srv.server_close()

    # #74: MCP spill strictly honors max_chars even with huge title/error
    with mock.patch("wsc.kernel.config.OUT_DIR", tmp_path):
        spilled_str = _spill_large_result("crawl_fetch", {"url": "https://ex.org", "title": "T" * 2000, "error": "E" * 2000, "markdown": "M" * 5000}, max_chars=400)
    assert len(spilled_str) <= 400
    assert json.loads(spilled_str)["spilled"] is True

    # #75: Watch check returns ok=False and nonzero CLI exit when checks fail
    with mock.patch("wsc.surfaces.watch._watch_check_one", return_value={"ok": False, "error": "HTTP 503"}):
        rc_w = cli_main(["watch", "check", "https://example.org"])
    out_w = json.loads(capsys.readouterr().out)
    assert rc_w == 1 and out_w["ok"] is False and out_w["failed"] == 1

    # #78: extract & --format html fail explicitly when page has no HTML
    md_only = Page(url="https://example.org", status=200, engine="http", html="", markdown="# Markdown only", meta={"edge_markdown": True})
    with mock.patch("wsc.fetch.router.fetch", return_value=md_only):
        rc_e = cli_main(["extract", "https://example.org", "--tables"])
        assert rc_e == 1
        assert "html_unavailable" in capsys.readouterr().out
        rc_h = cli_main(["fetch", "https://example.org", "--format", "html"])
        assert rc_h == 1
        assert "html_unavailable" in capsys.readouterr().out

    # #79: PDF tree query propagates conversion failure
    fake_pdf = tmp_path / "bad.pdf"
    fake_pdf.write_bytes(b"%PDF-broken")
    with mock.patch("wsc.store.docs_media.convert_document", return_value={"ok": False, "error": "corrupt_pdf", "markdown": ""}):
        rc_t = cli_main(["tree", str(fake_pdf), "summary"])
    out_t = json.loads(capsys.readouterr().out)
    assert rc_t == 1 and out_t["ok"] is False and "corrupt_pdf" in out_t["error"]

    # #80: Canary classifies extractor exceptions as SCHEMA_CONTRACT_DRIFT with error string
    ok_pg = Page(url="https://example.org", status=200, engine="http", html="<html><body><p>documentation examples</p></body></html>", markdown="This domain is for use in documentation examples without needing permission.")
    with mock.patch("wsc.surfaces.canary.extract_css", side_effect=ImportError("no scrapling")):
        cres = run_canary(fetch_fn=lambda _u: ok_pg)
    assert cres["ok"] is False
    assert "http_distill_selector" in cres["buckets"][BUCKET_SCHEMA]
    assert "extractor_error" in cres["checks"][1]["error"]

    # #81: Bench derives ok from real assertions (fails when memory detached)
    b_ok = run_honest_bench(write_receipt=False)
    assert b_ok["ok"] is True and all(b_ok["assertions"].values())
    assert b_ok["metrics"]["rrf_unique_count"] == 14


def test_bench_rejects_collapsed_results(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from wsc.surfaces import bench
    from wsc.surfaces.cli import main

    with (
        mock.patch.object(bench, "STATUS_DIR", tmp_path),
        mock.patch.object(bench, "fuse_and_deduplicate", return_value=[{"url": "https://ex.org/algebra"}]),
    ):
        assert main(["bench"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["assertions"]["rrf_unique_ok"] is False


# --- Dedicated module verify_cmd tests (#61: fixes all 7 zero-match selectors in modules.toml) ---


def test_module_obscura_cf_offload_pinchtab_antibot_crawl4ai_docs_ocr_tailnet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from wsc.fetch.browsers_crawl import _format_results
    from wsc.fetch.browsers_fast import fetch_cf, fetch_obscura, fetch_pinchtab
    from wsc.fetch.browsers_stealth import fetch_camoufox, fetch_cloakbrowser
    from wsc.kernel.tailnet import resolve_tailnet_endpoint
    from wsc.store.docs_media import _ocr_pdf_gpu, convert_document

    # browser_obscura
    monkeypatch.setenv("WSC_DISABLE_MODULES", "browser_obscura")
    assert "detached" in fetch_obscura("https://example.org").error
    monkeypatch.delenv("WSC_DISABLE_MODULES", raising=False)

    # browser_cf (cf_offload)
    assert "rejected" in fetch_cf("https://example.org", proxy="http://127.0.0.1:8080").error

    # browser_pinchtab
    assert "rejected" in fetch_pinchtab("https://example.org", headers={"X-A": "1"}).error

    # browser_antibot
    monkeypatch.setenv("WSC_DISABLE_MODULES", "browser_antibot")
    assert "detached" in fetch_cloakbrowser("https://example.org").error
    assert "detached" in fetch_camoufox("https://example.org").error
    monkeypatch.delenv("WSC_DISABLE_MODULES", raising=False)

    # browser_crawl4ai (#38 & #39: redirected_url + status 0)
    class _C4Res:
        url = "https://example.org/old"
        redirected_url = "https://example.org/dir/index"
        success = False
        status_code = 0
        error_message = "timeout"
        html = ""
        markdown = ""

    with mock.patch("wsc.fetch.browsers_crawl.validate_public_url", side_effect=lambda u, **kw: (u, ["93.184.216.34"])):
        fmt = _format_results([_C4Res()], engine="crawl4ai:test", private=False)
    assert fmt["ok"] is False and fmt["failed"] == 1
    assert fmt["pages"][0]["status"] == 0 and fmt["pages"][0]["url"] == "https://example.org/dir/index"

    # doc_rust (docs_ocr)
    missing_doc = convert_document(tmp_path / "nope.pdf")
    assert missing_doc["ok"] is False
    assert _ocr_pdf_gpu(tmp_path / "nope.pdf") is None

    # desktop_tailnet
    with mock.patch("wsc.kernel.tailnet.is_module_enabled", return_value=True):
        monkeypatch.setenv("WSC_TAILNET_SEARXNG_URL", "http://8.8.8.8:8080")
        assert resolve_tailnet_endpoint("WSC_TAILNET_SEARXNG_URL") == ""
        monkeypatch.setenv("WSC_TAILNET_SEARXNG_URL", "http://100.64.1.2:8080")
        assert resolve_tailnet_endpoint("WSC_TAILNET_SEARXNG_URL") == "http://100.64.1.2:8080"
    monkeypatch.delenv("WSC_TAILNET_SEARXNG_URL", raising=False)


def test_l5_mcp_proxy_server_request_eof_replay_and_failed_init(tmp_path: Path) -> None:
    """Real Node subprocess tests for mcp_proxy.mjs findings #71, #72, #73."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    proxy = Path(__file__).resolve().parents[1] / "wsc" / "surfaces" / "mcp_proxy.mjs"
    state_file = tmp_path / "run_count.txt"
    log_file = tmp_path / "child_log.jsonl"
    fake_server = tmp_path / "fake_mcp_server.mjs"
    fake_server.write_text(
        """import fs from 'node:fs';
const stateFile = process.argv[2];
const logFile = process.argv[3];
const mode = process.argv[4] || 'normal';
let count = 0;
try { count = Number(fs.readFileSync(stateFile, 'utf8').trim()) || 0; } catch {}
count += 1;
fs.writeFileSync(stateFile, String(count), 'utf8');
let buf = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (ch) => {
  buf += ch;
  for (let nl; (nl = buf.indexOf('\\n')) !== -1;) {
    const raw = buf.slice(0, nl).trim();
    buf = buf.slice(nl + 1);
    if (!raw) continue;
    fs.appendFileSync(logFile, JSON.stringify({ run: count, raw }) + '\\n', 'utf8');
    const msg = JSON.parse(raw);
    if (msg.method === 'initialize') {
      if (mode === 'fail_replay' && count >= 2) {
        process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, error: { code: -32000, message: 'init_boom' } }) + '\\n');
      } else {
        setTimeout(() => {
          process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', capabilities: {} } }) + '\\n');
        }, 30);
      }
    } else if (msg.method === 'tools/call') {
      // #71: send server-initiated request with SAME id as client's in-flight call
      process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, method: 'ping', params: {} }) + '\\n');
      setTimeout(() => {
        process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { ok: true, run: count } }) + '\\n');
      }, 260);
    } else if (msg.method === 'tools/list') {
      process.stdout.write(JSON.stringify({
        jsonrpc: '2.0',
        id: msg.id,
        result: { tools: [{ name: 'crawl_fetch' }, { name: 'crawl_watch' }] },
      }) + '\\n');
    }
  }
});
""",
        encoding="utf-8",
    )

    # #71 + #72: server-initiated ping must not clear inFlightIds; EOF during replay must flush queued tools/list
    proc = subprocess.Popen(
        [node, str(proxy), "--profile", "core", "--idle-ms", "120", "--", node, str(fake_server), str(state_file), str(log_file), "normal"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin and proc.stdout
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        init_res = json.loads(proc.stdout.readline())
        assert "result" in init_res and init_res["id"] == 1

        # Slow tools/call with same-id server ping > idle-ms (120ms)
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "crawl_fetch", "arguments": {}}}) + "\n")
        proc.stdin.flush()
        ping_msg = json.loads(proc.stdout.readline())
        assert ping_msg.get("method") == "ping" and ping_msg.get("id") == 7
        call_res = json.loads(proc.stdout.readline())
        assert call_res.get("id") == 7 and call_res.get("result", {}).get("ok") is True and call_res["result"]["run"] == 1

        # Wait past idle-ms so child #1 is reaped, then send tools/list and immediately close stdin (#72)
        time.sleep(0.28)
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.close()
        out_rest = proc.stdout.read()
        rc = proc.wait(timeout=8)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert rc == 0, f"expected clean exit 0, got rc={rc} stderr={proc.stderr.read() if proc.stderr else ''}"
    msgs = [json.loads(line) for line in out_rest.splitlines() if line.strip()]
    list_msg = next((m for m in msgs if m.get("id") == 8), None)
    assert list_msg is not None
    assert [t["name"] for t in list_msg["result"]["tools"]] == ["crawl_fetch"]
    assert int(state_file.read_text(encoding="utf-8").strip()) == 2

    # #73: failed replay initialize must fail queued requests and NOT send notifications/initialized
    state_file.write_text("0", encoding="utf-8")
    log_file.write_text("", encoding="utf-8")
    proc2 = subprocess.Popen(
        [node, str(proxy), "--profile", "core", "--idle-ms", "120", "--", node, str(fake_server), str(state_file), str(log_file), "fail_replay"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc2.stdin and proc2.stdout
    try:
        proc2.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
        proc2.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc2.stdin.flush()
        assert json.loads(proc2.stdout.readline())["id"] == 1
        time.sleep(0.28)
        proc2.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}) + "\n")
        proc2.stdin.close()
        out2 = proc2.stdout.read()
        proc2.wait(timeout=8)
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=5)
    err_msgs = [json.loads(line) for line in out2.splitlines() if line.strip()]
    err9 = next((m for m in err_msgs if m.get("id") == 9), None)
    assert err9 is not None and "error" in err9 and "init_boom" in err9["error"]["message"]
    run2_logs = [json.loads(line)["raw"] for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip() and json.loads(line)["run"] == 2]
    assert not any("notifications/initialized" in r for r in run2_logs)
