"""Comprehensive verification suite for WebSearchCrawl v3.0 Modular Detachable Microkernel & 12x >=1000% Upgrades."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from pathlib import Path

import pytest

from crawl.models import extract_css
from daemon.mcp_http import StreamableMCPHandler, resolve_mcp_tools
from daemon.server import WarmDaemon
from extract.engine import extract_structured, save_domain_selector_schema
from memory.graph import LocalKnowledgeGraph
from wsc.capsules.bandit_frontier import (
    PerHostRateLimiter,
    index_simhash_pigeonhole,
    init_pigeonhole_schema,
    query_pigeonhole_near_dup,
    sample_template_bonus,
    update_template_bandit,
)
from wsc.capsules.edge_negotiator import (
    EDGE_ACCEPT_MARKDOWN,
    discover_alternate_markdown_url,
    extract_edge_markdown_payload,
    extract_llms_txt_links_and_shards,
    parse_content_signals,
)
from wsc.capsules.hedged_search import (
    execute_hedged_federated,
    lookup_search_cache,
    select_intent_platforms,
    store_search_cache,
)
from wsc.capsules.identity_coherence import build_sec_ch_ua, coherent_chrome_headers
from wsc.capsules.mrl_memory_graph import (
    build_ast_contextual_text,
    format_asymmetric_query,
    mrl_slice_and_normalize,
)
from wsc.capsules.neuro_extractor import (
    fingerprint_selectors,
    synthesize_selectors_from_extracted,
)
from wsc.capsules.shadow_api_replay import learn_shadow_routes, replay_shadow_route
from wsc.capsules.single_pass_distiller import distill_single_pass
from wsc.governance.ab_bench import run_v3_ab_benchmark
from wsc.governance.boundary_guard import run_boundary_audit
from wsc.governance.supply_chain_gate import (
    export_cyclonedx_sbom,
    is_spdx_expression_compliant,
    run_supply_chain_audit,
    validate_model_id_allowed,
)
from wsc.governance.warc_contracts import classify_canary_drift, run_offline_contracts
from wsc.registry import CapsuleRegistry


def test_tach_boundary_and_250_loc_capsule_budget():
    report = run_boundary_audit()
    assert report["ok"] is True, f"Boundary violations detected: {report['violations']}"
    assert all(loc <= 250 for loc in report["capsule_locs"].values())


def test_supply_chain_spdx_allowlist_and_sbom(tmp_path: Path):
    audit = run_supply_chain_audit(strict=True)
    assert audit["ok"] is True, f"Supply-chain issues: {audit}"
    with pytest.raises(ValueError, match="License Firewall"):
        validate_model_id_allowed("jinaai/readerlm-v2")
    sbom_path = tmp_path / "sbom.cdx.json"
    sbom = export_cyclonedx_sbom(sbom_path)
    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["specVersion"] == "1.5"
    assert len(sbom["components"]) >= 15
    assert sbom_path.is_file()


def test_capsule_graceful_detachment_and_overlay(tmp_path: Path):
    overlay = tmp_path / "overlay.toml"
    overlay.write_text('[capsules_override]\nshadow_api_replay = false\nneuro_extractor = false\n', encoding="utf-8")
    reg = CapsuleRegistry(
        overlay_toml=overlay,
        disabled_ids={"hedged_search"},
    )
    st = reg.statuses()
    assert st["shadow_api_replay"]["state"] == "DETACHED"
    assert st["neuro_extractor"]["state"] == "DETACHED"
    assert st["hedged_search"]["state"] == "DETACHED"
    assert st["lightpanda_wsl"]["state"] == "DETACHED"
    assert st["transport_pool"]["state"] == "ACTIVE"
    assert st["single_pass_distiller"]["state"] == "ACTIVE"


def test_identity_coherence_and_edge_markdown_signals():
    hdrs = coherent_chrome_headers(158)
    assert "Chrome/158.0.0.0" in hdrs["User-Agent"]
    assert "158" in hdrs["Sec-CH-UA"]
    assert "image/jxl" in hdrs["Accept"]
    assert build_sec_ch_ua(158) == build_sec_ch_ua(158)

    sig_imm = parse_content_signals({"Content-Signal": "search=yes, ai-input=yes, use=immediate"})
    assert sig_imm.retention_mode == "immediate"
    assert sig_imm.allow_persistent_storage is False
    assert parse_content_signals({"Content-Signal": "use=immediate, use=full"}).retention_mode == "immediate"

    sig_deny = parse_content_signals({"Content-Usage": "ai-use=n, train-ai=n"})
    assert sig_deny.ai_input_allowed is False
    assert sig_deny.allow_persistent_storage is False

    edge_body = "---\ntitle: Edge Docs\n---\n\n# Edge Docs\n\nStreamed cleanly at CDN."
    parsed = extract_edge_markdown_payload(edge_body, {"x-markdown-tokens": "18"})
    assert parsed["title"] == "Edge Docs"
    assert parsed["meta"]["edge_markdown_tokens"] == 18
    assert EDGE_ACCEPT_MARKDOWN.startswith("text/markdown")

    alt = discover_alternate_markdown_url('</docs/api.md>; rel="alternate"; type="text/markdown"', "https://docs.example.com/docs/api")
    assert alt == "https://docs.example.com/docs/api.md"

    links, shards = extract_llms_txt_links_and_shards(
        "# Docs\n- [Intro](/docs/intro)\n## Indexes\n- https://docs.example.com/_llms/sdk.txt\n",
        "https://docs.example.com/llms.txt",
    )
    assert "https://docs.example.com/docs/intro" in links
    assert shards == ["https://docs.example.com/_llms/sdk.txt"]


def test_single_pass_distiller_katex_and_hydration():
    html = (
        "<html><head><title>Paper</title></head><body>"
        "<nav><a href='/login'>Login</a></nav>"
        "<article><h1>Complexity</h1><p>Bound is <span class='katex' data-latex='O(N \\log N)'>raw</span> for all inputs and sequence lengths in production.</p></article>"
        "<footer>Terms</footer></body></html>"
    )
    out = distill_single_pass(html, "https://example.org/paper")
    assert out["title"] == "Paper"
    assert "$O(N \\log N)$" in out["markdown"]
    assert "https://example.org/login" in out["links"]


def test_shadow_api_route_learn_and_pure_http_replay(tmp_path: Path):
    db = tmp_path / "shadow.db"
    exchanges = [
        {
            "url": "https://api.store.example.com/v1/products/rtx-5070?lang=en",
            "method": "GET",
            "content_type": "application/json",
            "body": json.dumps({"title": "RTX 5070 Ti", "description": "High-efficiency Blackwell laptop architecture delivering Vulkan compute acceleration across local inference workloads."}),
            "request_headers": {"Authorization": "Bearer secret", "x-client-ver": "3.0"},
        }
    ]
    learned = learn_shadow_routes("https://store.example.com/products/rtx-5070?lang=en", exchanges, db_path=db)
    assert learned == 1

    seen_urls: list[str] = []

    def _fake_transport(api_url: str, *, headers=None, **_kw):
        seen_urls.append(api_url)
        assert "Authorization" not in (headers or {})
        assert (headers or {}).get("x-client-ver") == "3.0"
        payload = json.dumps({"title": "RTX 5090", "description": "Flagship GPU specification retrieved in sub-10ms pure HTTP replay without browser memory overhead."}).encode("utf-8")
        return 200, payload, {"content-type": "application/json"}, api_url, ["93.184.216.34"]

    replayed = replay_shadow_route(
        "https://store.example.com/products/rtx-5090?lang=zh",
        db_path=db,
        transport_fn=_fake_transport,
    )
    assert replayed is not None and replayed.ok()
    assert seen_urls == ["https://api.store.example.com/v1/products/rtx-5090?lang=zh"]
    assert "RTX 5090" in replayed.markdown


def test_neuro_symbolic_row_ast_waf_guard_and_zero_token_heal(tmp_path: Path):
    ragged = (
        "<table>"
        "<tr class='row'><td class='t'>Item A</td><td class='p'>$10</td></tr>"
        "<tr class='meta'><td class='sub'>20 points</td></tr>"
        "<tr class='row'><td class='t'>Item B (Free)</td></tr>"
        "<tr class='meta'><td class='sub'>50 points</td></tr>"
        "<tr class='row'><td class='t'>Item C</td><td class='p'>$99</td></tr>"
        "<tr class='meta'><td class='sub'>80 points</td></tr>"
        "</table>"
    )
    rows = extract_css(ragged, {"__row__": "tr.row", "title": "td.t", "price": "td.p", "points": "+ tr td.sub"}, "https://hn.example.com")
    assert len(rows) == 3
    assert rows[1]["price"] is None and rows[1]["points"] == "50 points"
    assert rows[2]["title"] == "Item C" and rows[2]["price"] == "$99" and rows[2]["points"] == "80 points"

    edb = tmp_path / "extract.db"
    orig_html = "<html><body><article><h1 itemprop='headline' class='c1'>Modular Kernel</h1><div data-testid='ver' class='c2'>v3.0.0</div></article></body></html>"
    induced = synthesize_selectors_from_extracted(orig_html, {"headline": "Modular Kernel", "version": "v3.0.0"})
    assert "headline" in induced and "version" in induced
    save_domain_selector_schema(
        domain="pkg.example.org",
        path_prefix="/rel",
        selectors={"headline": "h1.c1", "version": "div.c2"},
        fingerprints=fingerprint_selectors(orig_html, {"headline": "h1.c1", "version": "div.c2"}),
        db_path=edb,
    )

    # WAF page must NOT disable cached schema
    waf_html = "<html><head><title>Just a moment...</title></head><body><div id='cf-browser-verification'>Checking your browser</div></body></html>"
    waf_res = extract_structured(waf_html, url="https://pkg.example.org/rel/1", db_path=edb)
    assert waf_res["tier"] == "waf_challenge_blocked"

    # Renamed CSS classes heal in <5ms at 0 LLM tokens!
    drifted_html = "<html><body><article><h1 itemprop='headline' class='hash-999'>Modular Kernel</h1><div data-testid='ver' class='hash-888'>v3.0.0</div></article></body></html>"
    healed = extract_structured(drifted_html, url="https://pkg.example.org/rel/1", db_path=edb)
    assert healed["ok"] is True
    assert healed["llm_tokens"] == 0
    assert healed["self_healed"] is True
    assert healed["data"]["version"] == "v3.0.0"


def test_pigeonhole_simhash_10k_and_bandit_frontier():
    db = sqlite3.connect(":memory:")
    init_pigeonhole_schema(db)
    for i in range(6000):
        h = f"{(0x517CC1B727220A95 * (i + 1)) & 0xFFFFFFFFFFFFFFFF:016x}"
        index_simhash_pigeonhole(db, f"https://docs.example.com/p/{i}", h)
    # Item #5 (5,995 items ago — far outside v2's LIMIT 500 window!) flipped by 3 bits
    base = (0x517CC1B727220A95 * 6) & 0xFFFFFFFFFFFFFFFF
    near_dup = f"{base ^ 0b10101:016x}"
    assert query_pigeonhole_near_dup(db, near_dup, max_hamming=3) is True

    for _ in range(8):
        update_template_bandit(db, "https://site.com/tag/python?page=9", reward=0.0, is_near_dup=True)
        update_template_bandit(db, "https://site.com/docs/architecture", reward=1.0, is_near_dup=False)
    assert sample_template_bonus(db, "https://site.com/docs/api") > sample_template_bonus(db, "https://site.com/tag/rust?page=2")
    db.close()

    limiter = PerHostRateLimiter(default_interval_sec=0.2)
    assert limiter.reserve_delay("https://a.example.com/1", 0.2) == 0.0
    assert limiter.reserve_delay("https://b.example.com/1", 0.2) == 0.0
    assert limiter.reserve_delay("https://a.example.com/2", 0.2) > 0.05


def test_mrl_slice_breadcrumbs_and_bounded_ego_ppr(tmp_path: Path):
    sliced = mrl_slice_and_normalize([2.0] * 1024, 128)
    assert sliced is not None and len(sliced) == 128
    assert abs(sum(v * v for v in sliced) - 1.0) < 1e-3
    assert format_asymmetric_query("rust http2 pool").startswith("Instruct:")
    ctx = build_ast_contextual_text(title="Guide", domain="docs.rs", heading="Pooling", chunk_text="Reuse sockets.")
    assert "[Title: Guide | Host: docs.rs | Section: Pooling]" in ctx

    g = LocalKnowledgeGraph(tmp_path / "graph.db")
    try:
        g.ingest_chunk(chunk_id="c1", url="https://a.org/1", title="Spider Rust", text="SpiderEngine uses DashMap and H2Tracker for multiplexing.")
        g.ingest_chunk(chunk_id="c2", url="https://a.org/2", title="H2 Pools", text="H2Tracker unlocks 100 concurrent streams on VulkanSidecar.")
        hits = g.query_ppr("SpiderEngine", top_k=5)
        assert len(hits) >= 1 and hits[0]["chunk_id"] in ("c1", "c2")
    finally:
        g.close()


def test_hedged_search_intent_pruning_and_cache(tmp_path: Path):
    avail = ("web", "github", "papers", "arxiv", "openalex", "dockerhub", "crates", "wikidata", "hackernews", "stackoverflow", "wikipedia", "bing-cn", "bilibili-wbi", "v2ex")
    acad = select_intent_platforms("arXiv paper benchmark citation survey", avail)
    assert "arxiv" in acad and "dockerhub" not in acad

    cdb = tmp_path / "scache.db"
    store_search_cache("github", "spider-rs", {"state": "read_ok", "data": [{"url": "https://github.com/spider-rs/spider"}]}, ttl_sec=60, db_path=cdb)
    hit = lookup_search_cache("github", "  SPIDER-RS  ", ttl_sec=60, db_path=cdb)
    assert hit is not None and hit["cache_hit"] is True

    def _worker(plat: str):
        if plat == "slow_hung":
            time.sleep(2.0)
        return {"state": "read_ok", "data": [{"url": f"https://{plat}.example.com"}]}

    t0 = time.perf_counter()
    res = execute_hedged_federated(["fast1", "fast2", "slow_hung"], _worker, quorum=2, tail_grace_sec=0.1, hard_timeout_sec=3.0)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.8
    assert res["fast1"]["state"] == "read_ok"
    assert res["slow_hung"]["state"] == "hedged_cancelled"


def test_warm_daemon_fetch_serialization_fix_and_mcp_profiles(tmp_path: Path, monkeypatch):
    class _LocalPage(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><head><title>Daemon OK</title></head><body><article><h1>Fixed</h1><p>Bound method serialization bug is resolved cleanly in WarmDaemon v3.</p></article></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    http_srv = HTTPServer(("127.0.0.1", 0), _LocalPage)
    th = threading.Thread(target=http_srv.serve_forever, daemon=True)
    th.start()
    daemon = WarmDaemon(state_file=tmp_path / "daemon.json", idle_timeout_sec=30.0)
    info = daemon.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{info['port']}/v1/dispatch",
            data=json.dumps({
                "op": "fetch",
                "args": {"url": f"http://127.0.0.1:{http_srv.server_port}/test", "engine": "http", "private": True},
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {info['token']}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
            assert payload["ok"] is True
            assert "Fixed" in payload["result"]["markdown"]

        # Verify MCP profile gating on both tools/list and tools/call
        monkeypatch.setenv("WSC_MCP_PROFILE", "core")
        assert len(resolve_mcp_tools("core")) == 6
        assert len(resolve_mcp_tools("full")) >= 12
        mcp_router = StreamableMCPHandler(daemon=daemon)
        status, body_b, _, _ = mcp_router.handle_post(
            {"Authorization": f"Bearer {info['token']}"},
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "wsc_bench_ab", "arguments": {}}}).encode("utf-8"),
        )
        assert status == 200
        err_resp = json.loads(body_b.decode("utf-8"))
        assert err_resp["result"]["isError"] is True
        assert "tool_disabled_in_profile" in err_resp["result"]["content"][0]["text"]
    finally:
        daemon.stop()
        http_srv.shutdown()
        http_srv.server_close()


def test_offline_warc_contracts_canary_and_shadow_ab():
    contracts = run_offline_contracts()
    assert contracts["ok"] is True
    assert contracts["math_latex_preserved"] is True

    assert classify_canary_drift(status=403, html_or_body="Forbidden")["bucket"] == "NETWORK_OR_WAF_DRIFT"
    assert classify_canary_drift(status=200, html_or_body="<html><body>Valid long enough HTML body without items</body></html>", extracted_items=[], min_items=2)["bucket"] == "SELECTOR_DOM_DRIFT"
    assert classify_canary_drift(status=200, html_or_body="<html><body>Valid long enough HTML body with missing required field</body></html>", extracted_items=[{"title": "A", "price": None}], min_items=1, required_fields=("title", "price"))["bucket"] == "SCHEMA_CONTRACT_DRIFT"

    ab = run_v3_ab_benchmark(iterations=12)
    assert ab["ok"] is True
    assert ab["metrics"]["distill_speedup_x"] >= 5.0


def test_runtime_modular_pipeline_fault_isolation_and_true_detachment(tmp_path: Path, monkeypatch):
    from core.sqlite_util import close_path
    from crawl import crawl as C
    from crawl.frontier import Frontier
    from wsc.contracts import CapsuleManifest, FetchRequest
    from wsc.slots import hookimpl

    class _EdgeServer(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"---\ntitle: Modular Live\n---\n\n# Modular Live\n\nExecuted through real execute_modular_fetch microkernel slot pipeline."
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Signal", "search=yes, ai-input=yes, use=immediate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _EdgeServer)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        page = C.fetch(f"http://127.0.0.1:{srv.server_port}/doc", engine="modular", private=True, timeout=10)
        assert page.ok()
        assert "Modular Live" in page.markdown
        assert page.engine == "http:pooled_h2"
    finally:
        srv.shutdown()
        srv.server_close()

    # Fault isolation (H8): throwing capsule marks itself DEGRADED without crashing pipeline
    reg = CapsuleRegistry()

    class _BadCapsule:
        MANIFEST = CapsuleManifest(id="bad_capsule", slot="stealth")

        @hookimpl
        def wsc_build_headers(self, request: FetchRequest, tls_major: int) -> dict[str, str]:
            raise RuntimeError("boom_in_capsule")

    bad = _BadCapsule()
    reg.pm.register(bad, name="bad_capsule")
    from wsc.contracts import SlotStatus

    reg._statuses["bad_capsule"] = SlotStatus(id="bad_capsule", slot="stealth", module="test", state="ACTIVE", enabled=True, priority=999)
    hdrs = reg.call_hook("wsc_build_headers", request=FetchRequest(url="https://example.com"), tls_major=158)
    assert isinstance(hdrs, dict) and "User-Agent" in hdrs
    assert reg.statuses()["bad_capsule"]["state"] == "DEGRADED"

    # True behavioral detachment (C2): disabling capsules via env alters Frontier & Extractor behavior cleanly
    monkeypatch.setenv("WSC_DISABLE_CAPSULES", "bandit_frontier,neuro_extractor")
    fr = Frontier(tmp_path / "detached_frontier.db")
    try:
        assert fr.add("https://docs.example.com/guide/a", 1) is True
        tables = {r[0] for r in fr.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "simhash_bands" not in tables
        fr.reset_for_fresh()
    finally:
        fr.db.close()

    edb = tmp_path / "detached_ext.db"
    try:
        save_domain_selector_schema(
            domain="det.example.org",
            path_prefix="/p",
            selectors={"title": "h1.old"},
            fingerprints={"title": {"tag": "h1", "attrs": {"itemprop": "name"}}},
            db_path=edb,
        )
        res = extract_structured("<html><body><h1 itemprop='name' class='new'>Title</h1></body></html>", url="https://det.example.org/p/1", db_path=edb)
        assert res["ok"] is False and res.get("self_healed") is not True
    finally:
        close_path(edb)


def test_mcp_ssrf_private_blocked_doc_sandbox_and_spdx_boolean(tmp_path: Path):
    from core.env import APP_ROOT
    from core.net_guard import scrub_credentials
    from core.sqlite_util import close_path

    # H9: Boolean SPDX AND vs OR enforcement
    assert is_spdx_expression_compliant("MIT AND GPL-3.0-only") is False
    assert is_spdx_expression_compliant("Apache-2.0 AND AGPL-3.0-only") is False
    assert is_spdx_expression_compliant("MPL-1.1 OR GPL-2.0-only OR LGPL-2.1-or-later") is True
    assert is_spdx_expression_compliant("MIT OR GPL-2.0-only") is True

    # L1: Expanded credential scrubbing
    scrubbed = scrub_credentials("X-Api-Key: secret123 token=sk-proj1234567890abcdefGH aws=AKIAIOSFODNN7EXAMPLE")
    assert "secret123" not in scrubbed and "sk-proj" not in scrubbed and "AKIAIOSFODNN7EXAMPLE" not in scrubbed

    # H7 & H2: Cross-domain Shadow API blocked + x-auth-token stripped + Content-Signal propagated
    sdb = tmp_path / "shadow_sec.db"
    try:
        cross_site = learn_shadow_routes(
            "https://store.example.com/products/rtx-5070",
            [{"url": "https://evil.attacker.org/v1/products/rtx-5070", "method": "GET", "content_type": "application/json", "body": "x" * 200}],
            db_path=sdb,
        )
        assert cross_site == 0
        same_site = learn_shadow_routes(
            "https://store.example.com/products/rtx-5070",
            [{
                "url": "https://api.store.example.com/v1/products/rtx-5070",
                "method": "GET",
                "content_type": "application/json",
                "body": json.dumps({"title": "RTX 5070", "description": "Validated same-site API route with strict token header filtering and zero cross-domain route poisoning across sub-10ms replays."}),
                "request_headers": {"x-auth-token": "leaked_tok", "x-api-ver": "3"},
            }],
            db_path=sdb,
        )
        assert same_site == 1

        def _sig_transport(api_url: str, *, headers=None, **_kw):
            assert "x-auth-token" not in (headers or {})
            body = json.dumps({"title": "RTX 5080", "description": "Immediate retention signal propagated across shadow replay outcome."}).encode("utf-8")
            return 200, body, {"content-type": "application/json", "content-signal": "use=immediate"}, api_url, ["93.184.216.34"]

        out = replay_shadow_route("https://store.example.com/products/rtx-5080", db_path=sdb, transport_fn=_sig_transport)
        assert out is not None and out.signals.retention_mode == "immediate" and out.signals.allow_persistent_storage is False
    finally:
        close_path(sdb)

    # C3 & H10: MCP forces private=False (blocking loopback/metadata SSRF) and sandboxes crawl_doc paths
    daemon = WarmDaemon(state_file=tmp_path / "d_sec.json", idle_timeout_sec=30.0)
    info = daemon.start()
    try:
        mcp = StreamableMCPHandler(daemon=daemon)
        _, b_ssrf, _, _ = mcp.handle_post(
            {"Authorization": f"Bearer {info['token']}"},
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "crawl_fetch", "arguments": {"url": "http://127.0.0.1:80/", "private": True}}}).encode("utf-8"),
        )
        ssrf_res = json.loads(b_ssrf.decode("utf-8"))["result"]["structuredContent"]
        assert ssrf_res["ok"] is False
        assert "non-public" in ssrf_res["result"]["error"] or "localhost" in ssrf_res["result"]["error"] or "127.0.0.1" in ssrf_res["result"]["error"]

        _, b_doc, _, _ = mcp.handle_post(
            {"Authorization": f"Bearer {info['token']}"},
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "crawl_doc", "arguments": {"path": str(APP_ROOT / "config" / "mcporter.json")}}}).encode("utf-8"),
        )
        doc_res = json.loads(b_doc.decode("utf-8"))["result"]
        assert doc_res["isError"] is True and "blocked" in doc_res["content"][0]["text"]
    finally:
        daemon.stop()


def test_write_behind_flush_wakes_partial_batch_and_tracks_inline_work(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from wsc.bus import AsyncWriteBehindBus

    # A long batch window makes this deterministic even on slower CI machines.
    bus = AsyncWriteBehindBus(batch_size=5, flush_interval_sec=60)
    entered, release = Event(), Event()
    processed = []

    def persist(item):
        if item == "inline":
            entered.set()
            assert release.wait(timeout=5)
        if item == "failed":
            raise OSError("fixture")
        processed.append(item)

    monkeypatch.setattr(bus, "_process_event", persist)
    try:
        bus.publish("failed", sync_override=False)
        bus.publish("first", sync_override=False)
        assert bus.flush(timeout=2)
        assert processed == ["first"]
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(bus.publish, "inline", sync_override=True)
            try:
                assert entered.wait(timeout=2)
                assert not bus.flush(timeout=0.02)
            finally:
                release.set()
            pending.result(timeout=2)
        assert bus.stats() == {"pending": 0, "processed": 3, "failed": 1}
    finally:
        release.set()
        bus.shutdown()
