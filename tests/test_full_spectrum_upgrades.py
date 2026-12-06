"""Regression tests for full-spectrum Wave 1-5 upgrades (recall, Ego-Lite, perf/bugs, HAR, GPU vision, offload)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AR_ROOT = ROOT / "search" / "agent-reach"
for _p in (str(ROOT), str(AR_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def test_search_recall_excludes_bing_cn_for_english_queries_and_filters_seo_noise():
    from agent_reach.reading import platform_fallback as pf

    assert pf._should_use_bing_cn("spider-rs OR lightpanda OR firecrawl", None, None) is False
    assert pf._should_use_bing_cn("小说基本功", None, None) is True
    assert pf._should_use_bing_cn("python tutorial", "zh-CN", None) is True
    assert pf._should_use_bing_cn("python", None, "zhihu.com") is True

    noisy = [
        {"title": "蜘蛛纸牌在线玩", "url": "https://junk.example/1"},
        {"title": "搜狗输入法官网下载", "url": "https://junk.example/2"},
        {"title": "Python 异步爬虫实战", "url": "https://ok.example/3"},
    ]
    cleaned = pf._filter_bing_cn_rows(noisy, "Python 异步爬虫")
    assert len(cleaned) == 1
    assert cleaned[0]["url"] == "https://ok.example/3"


def test_katex_math_dedup_and_single_pass_links():
    from crawl.models import to_markdown_with_links
    from wsc.capsules.single_pass_distiller import distill_single_pass

    html = (
        "<html><head><title>Math Page</title></head><body><article>"
        "<h1>Formula</h1>"
        "<p>See <span class='katex' data-latex='E=mc^2'><math><annotation encoding='application/x-tex'>E=mc^2</annotation></math></span> "
        "and visit <a href='/docs/start#top'>Start</a> plus <a href='https://Example.ORG/guide'>Guide</a>.</p>"
        "</article></body></html>"
    )
    res = distill_single_pass(html, "https://example.org/blog/post")
    assert res["meta"]["math_preserved"] == 1
    assert "https://example.org/docs/start" in res["links"]
    assert "https://example.org/guide" in res["links"]

    md, txt, links = to_markdown_with_links(html, "https://example.org/blog/post")
    assert "E=mc^2" in md
    assert "https://example.org/docs/start" in links


def test_graph_indexed_seed_matching_stops_substring_explosion(tmp_path: Path):
    from memory.graph import LocalKnowledgeGraph

    g = LocalKnowledgeGraph(tmp_path / "g.db")
    try:
        g.db.execute("BEGIN")
        for i in range(1, 200):
            g.db.execute(
                "INSERT INTO entities(id, canonical_name, norm_key, entity_type, updated_at) VALUES (?, ?, ?, 'TECH', 1.0)",
                (i, f"Node{i}", f"node{i}"),
            )
        g.db.commit()
        seeds = g._match_seed_entities("node1")
        assert seeds == [1]
    finally:
        g.close()


def test_pigeonhole_simhash_update_deletes_stale_bands_and_limiter_evicts_cleanly():
    from wsc.capsules.bandit_frontier import (
        PerHostRateLimiter,
        index_simhash_pigeonhole,
        init_pigeonhole_schema,
    )

    db = sqlite3.connect(":memory:")
    init_pigeonhole_schema(db)
    index_simhash_pigeonhole(db, "https://example.org/a", "1111222233334444")
    assert db.execute("SELECT COUNT(*) FROM simhash_bands").fetchone()[0] == 4
    index_simhash_pigeonhole(db, "https://example.org/a", "aaaabbbbccccdddd")
    assert db.execute("SELECT COUNT(*) FROM simhash_bands").fetchone()[0] == 4
    db.close()

    lim = PerHostRateLimiter(default_interval_sec=0.05, max_hosts=8)
    for i in range(12):
        lim.reserve_delay(f"https://h{i}.example.org/p")
        lim.record_latency(f"https://h{i}.example.org/p", 0.2)
    assert 4 <= len(lim._next_ok) <= 9
    assert len(lim._ema_sec) <= 12


def test_har_compiler_learns_public_json_route_and_rejects_private(tmp_path: Path):
    from crawl.har_compiler import compile_har_to_shadow_routes

    har = {
        "log": {
            "pages": [{"title": "https://shop.example.org/products/42"}],
            "entries": [
                {
                    "request": {"method": "GET", "url": "http://127.0.0.1:8080/internal/42", "headers": []},
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {"mimeType": "application/json", "text": json.dumps({"secret": "x" * 100})},
                    },
                },
                {
                    "request": {
                        "method": "GET",
                        "url": "https://api.shop.example.org/v1/products/42",
                        "headers": [
                            {"name": "Accept", "value": "application/json"},
                            {"name": "Authorization", "value": "Bearer secret"},
                        ],
                    },
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {"mimeType": "application/json", "text": json.dumps({"title": "GPU", "desc": "y" * 120})},
                    },
                },
            ],
        }
    }
    db = tmp_path / "shadow.db"
    res = compile_har_to_shadow_routes(har, db_path=db)
    assert res["ok"] is True
    assert res["learned"] == 1
    assert res["candidates"] == 1


def test_ego_lite_worker_has_pre_nav_route_guard_and_parallel_spaces():
    from crawl.engines import ego_lite_engine

    assert "page.route('**/*'" in ego_lite_engine._WORKER_TEMPLATE
    assert "isBlockedUrl" in ego_lite_engine._WORKER_TEMPLATE
    assert "activeSpaces" in ego_lite_engine._WORKER_TEMPLATE
    assert ego_lite_engine.lint_ego_script(ego_lite_engine._WORKER_TEMPLATE) == []


def test_frontier_add_many_and_non_durable_flush(tmp_path: Path, monkeypatch):
    from crawl.frontier import Frontier

    fr = Frontier(tmp_path / "f.db")
    try:
        added = fr.add_many(
            ["https://docs.example.org/a", "https://docs.example.org/b", "https://docs.example.org/c"],
            depth=1,
            query="docs",
        )
        assert added == 3
        monkeypatch.setenv("WSC_DURABLE", "0")
        assert fr.stats().get("pending") == 3
    finally:
        fr.close()


def test_gpu_vision_enforces_loopback_and_cua_bridge_fallback(tmp_path: Path, monkeypatch):
    from gpu.llama_sidecar import LlamaSidecarClient
    from wsc.capsules import cua_vision_bridge

    img = tmp_path / "screen.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    remote = LlamaSidecarClient(base_url="https://evil.example.org")
    with pytest.raises(ValueError, match="loopback"):
        remote.locate_ui_element(img, "Submit", screen_width=1920, screen_height=1080)

    uia_hit = cua_vision_bridge.resolve_click_target(
        uia_match={"found": True, "x": 120, "y": 240},
        screenshot_path=img,
        target_description="Submit",
        screen_width=1920,
        screen_height=1080,
    )
    assert uia_hit["source"] == "uia" and uia_hit["x"] == 120

    monkeypatch.setenv("CUA_DRIVER_DISABLED", "1")
    det = cua_vision_bridge.resolve_click_target(
        uia_match=None,
        screenshot_path=img,
        target_description="Submit",
        screen_width=1920,
        screen_height=1080,
    )
    assert det["source"] == "detached" and det["found"] is False


def test_cf_browser_run_and_tailnet_offload_guards(monkeypatch):
    from wsc.capsules import cf_browser_run, tailnet_offload

    p_priv = cf_browser_run.fetch_markdown("http://127.0.0.1:8080/x", private=False)
    assert not p_priv.ok() and "blocked" in (p_priv.error or "").lower()

    p_ck = cf_browser_run.fetch_markdown("https://example.org", cookies="sid=1")
    assert not p_ck.ok() and "cookies" in (p_ck.error or "").lower()

    monkeypatch.setenv("WSC_CF_OFFLOAD_DISABLED", "1")
    assert cf_browser_run.available() is False

    assert tailnet_offload.is_tailnet_worker_url("http://100.112.161.6:8888") is True
    assert tailnet_offload.is_tailnet_worker_url("http://127.0.0.1:8888") is False
    assert tailnet_offload.is_tailnet_worker_url("https://example.org") is False

    with pytest.raises(ValueError, match="CGNAT"):
        tailnet_offload.search_remote_searxng("python", worker_url="http://127.0.0.1:8888")


def test_mcp_proxy_core_profile_filters_tools_list():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    mock_js = (
        "process.stdin.setEncoding('utf8');"
        "process.stdin.on('data', d => {"
        "  const m = JSON.parse(d.trim());"
        "  if (m.method === 'tools/list') {"
        "    console.log(JSON.stringify({jsonrpc:'2.0',id:m.id,result:{tools:["
        "      {name:'crawl_fetch'},{name:'crawl_doctor'},{name:'crawl_doc'},{name:'crawl_browser_audit'}"
        "    ]}}));"
        "  }"
        "});"
    )
    proc = subprocess.run(
        [node, str(ROOT / "wsc" / "mcp_proxy.mjs"), "--profile", "core", "--", node, "-e", mock_js],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    msg = json.loads(proc.stdout.strip().splitlines()[0])
    names = [t["name"] for t in msg["result"]["tools"]]
    assert names == ["crawl_fetch", "crawl_doc"]

