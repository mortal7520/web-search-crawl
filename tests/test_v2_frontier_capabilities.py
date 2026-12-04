"""TDD tests for Phase 8: WARC replay, GBNF /extract, Watch+Diff, 3-table PPR GraphRAG, Streamable HTTP MCP 2025-11-25."""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest


def test_warc_store_post_decompress_sha256_and_offline_replay(tmp_path: Path):
    from crawl.warc_store import WarcArchiveStore

    store = WarcArchiveStore(tmp_path / "warc")
    try:
        body_bytes = "<html><body><h1>离线确定性回放</h1><p>ISO 28500 WARC replay</p></body></html>".encode("utf-8")
        expected_sha = hashlib.sha256(body_bytes).hexdigest()
        # Include non-ASCII header value to pin warcio #128 sanitization
        rec = store.archive_response(
            url="https://example.org/article/1",
            status=200,
            headers={"Content-Type": "text/html; charset=utf-8", "X-Custom-Note": "中文头测试"},
            body=body_bytes,
        )
        assert rec["payload_sha256"] == expected_sha
        assert Path(rec["warc_file"]).is_file()

        replayed = store.replay("https://example.org/article/1")
        assert replayed is not None
        assert replayed["status"] == 200
        assert replayed["payload_sha256"] == expected_sha
        assert replayed["body_bytes"] == body_bytes
    finally:
        store.close()


def test_independent_warc_writers_and_reopen(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from crawl.warc_store import WarcArchiveStore, get_warc_store

    writers = [WarcArchiveStore(tmp_path) for _ in range(4)]
    start = Barrier(len(writers))

    def write(i):
        start.wait(timeout=5)
        for j in range(6):
            url = f"https://fixture.example/{i}/{j}"
            writers[i].archive_response(url=url, status=200, body=url, headers={"Set-Cookie": "fixture"})

    try:
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(write, range(4)))
        assert writers[0].stats()["records"] == 24
        for i in range(4):
            for j in range(6):
                url = f"https://fixture.example/{i}/{j}"
                record = writers[0].replay(url)
                assert record["verified_digest"] and record["body_text"] == url
                assert "Set-Cookie" not in record["headers"]
    finally:
        for writer in writers:
            writer.close()
    get_warc_store(tmp_path).close()
    reopened = get_warc_store(tmp_path)
    try:
        assert reopened.stats()["unique_urls"] == 24
    finally:
        reopened.close()


def test_two_tier_extract_schema_cache_drift_breaker_and_gbnf(tmp_path: Path):
    from extract.engine import extract_structured, json_schema_to_gbnf, save_domain_selector_schema

    db_path = tmp_path / "extract.db"
    # 1. Tier A cached CSS selector extraction (0 tokens)
    save_domain_selector_schema(
        domain="shop.example.com",
        path_prefix="/p/",
        selectors={"title": "h1.prod-title", "price": "span.price"},
        db_path=db_path,
    )
    html_ok = "<html><body><h1 class='prod-title'>RTX 5070 Ti</h1><span class='price'>$799</span></body></html>"
    r1 = extract_structured(
        html_ok,
        url="https://shop.example.com/p/gpu-5070ti",
        schema={"type": "object", "properties": {"title": {"type": "string"}, "price": {"type": "string"}}},
        db_path=db_path,
    )
    assert r1["ok"] is True
    assert r1["tier"] == "css_cache"
    assert r1["llm_tokens"] == 0
    assert r1["data"] == {"title": "RTX 5070 Ti", "price": "$799"}

    # 2. Structural drift breaker triggers when site DOM redesigns (100% null fields)
    html_drifted = "<html><body><div class='v2-card'><h2>RTX 5070 Ti</h2><b>$799</b></div></body></html>"
    r2 = extract_structured(
        html_drifted,
        url="https://shop.example.com/p/gpu-5070ti",
        schema={"type": "object", "properties": {"title": {"type": "string"}, "price": {"type": "string"}}},
        db_path=db_path,
    )
    assert r2["drift_detected"] is True

    # 3. JSON Schema -> GBNF compiler produces valid llama.cpp grammar
    gbnf = json_schema_to_gbnf(
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "score": {"type": "number"},
                "status": {"type": "string", "enum": ["ok", "fail"]},
            },
            "required": ["name", "score"],
        }
    )
    assert "root ::=" in gbnf
    assert '\\"name\\"' in gbnf and '\\"ok\\"' in gbnf and '\\"fail\\"' in gbnf


def test_watch_engine_zero_token_304_diff_and_rss(tmp_path: Path):
    from watch.engine import WatchEngine

    we = WatchEngine(tmp_path / "watch.db")
    try:
        wid = we.add_watch(
            url="https://releases.example.org/app",
            selector="div.ver",
            name="App Releases",
        )
        # First snapshot baseline
        c1 = we.evaluate_fetch(
            wid,
            status=200,
            html="<html><body><div class='ver'>v1.0.0 stable</div></body></html>",
            etag='"etag-1"',
        )
        assert c1["changed"] is True
        assert c1["llm_tokens"] == 0

        # 304 Not Modified -> 0 tokens, no change
        c2 = we.evaluate_fetch(wid, status=304, html="", etag='"etag-1"')
        assert c2["changed"] is False
        assert c2["llm_tokens"] == 0

        # Same text under different boilerplate -> 0 tokens, no change
        c3 = we.evaluate_fetch(
            wid,
            status=200,
            html="<html><body><nav>Ad 99</nav><div class='ver'>v1.0.0 stable</div></body></html>",
            etag='"etag-2"',
        )
        assert c3["changed"] is False
        assert c3["llm_tokens"] == 0

        # Real change -> unified diff + RSS entry
        c4 = we.evaluate_fetch(
            wid,
            status=200,
            html="<html><body><div class='ver'>v2.0.0 security release</div></body></html>",
            etag='"etag-3"',
        )
        assert c4["changed"] is True
        assert "-v1.0.0 stable" in c4["diff"]
        assert "+v2.0.0 security release" in c4["diff"]

        rss = we.render_rss()
        assert "<rss" in rss and "App Releases" in rss and "v2.0.0" in rss
    finally:
        we.close()


def test_local_knowledge_graph_3_table_ppr_multihop(tmp_path: Path):
    from memory.graph import LocalKnowledgeGraph

    g = LocalKnowledgeGraph(tmp_path / "graph.db")
    try:
        g.ingest_chunk(
            chunk_id="c1",
            url="https://docs.example.org/a",
            title="Alpha Engine",
            text="AlphaEngine relies on BetaIndex for ultra-fast vector indexing.",
            entities=[("AlphaEngine", "TECH"), ("BetaIndex", "TECH")],
            relations=[("AlphaEngine", "uses", "BetaIndex")],
        )
        g.ingest_chunk(
            chunk_id="c2",
            url="https://docs.example.org/b",
            title="Beta Index",
            text="BetaIndex achieves GammaThroughput on RTX5070Ti hardware.",
            entities=[("BetaIndex", "TECH"), ("GammaThroughput", "METRIC"), ("RTX5070Ti", "HW")],
            relations=[("BetaIndex", "achieves", "GammaThroughput"), ("BetaIndex", "runs_on", "RTX5070Ti")],
        )
        # Querying AlphaEngine should reach 2-hop chunk c2 (GammaThroughput / RTX5070Ti) via PPR!
        hits = g.query_ppr("AlphaEngine", top_k=5)
        chunk_ids = [h["chunk_id"] for h in hits]
        assert "c1" in chunk_ids
        assert "c2" in chunk_ids

        # Recursive CTE 2-hop neighborhood must also surface BetaIndex and GammaThroughput
        neighbors = g.cte_neighbors("AlphaEngine", max_hops=2)
        names = {n["canonical_name"] for n in neighbors}
        assert "BetaIndex" in names and "GammaThroughput" in names
    finally:
        g.close()


def test_streamable_http_mcp_2025_11_25_origin_tasks_and_ui(tmp_path: Path):
    from daemon.server import WarmDaemon

    d = WarmDaemon(state_file=tmp_path / "daemon.json", idle_timeout_sec=30.0)
    info = d.start()
    try:
        base = f"http://127.0.0.1:{info['port']}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "Authorization": f"Bearer {info['token']}",
        }

        # 1. Evil Origin -> 403 Forbidden
        req_evil = urllib.request.Request(
            f"{base}/mcp",
            data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            headers={**headers, "Origin": "https://attacker.evil"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_evil, timeout=3)
        assert exc.value.code == 403

        # 2. Initialize returns 2025-11-25 protocol header + tasks capability
        req_init = urllib.request.Request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_init, timeout=3) as resp:
            assert resp.headers.get("MCP-Protocol-Version") == "2025-11-25"
            init_body = json.loads(resp.read().decode("utf-8"))
        assert init_body["result"]["protocolVersion"] == "2025-11-25"
        assert "tasks" in init_body["result"]["capabilities"]

        # 3. tools/list returns unified crawl + search + V2 tools
        req_list = urllib.request.Request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_list, timeout=3) as resp:
            tools_body = json.loads(resp.read().decode("utf-8"))
        tool_names = {t["name"] for t in tools_body["result"]["tools"]}
        assert {"crawl_fetch", "search", "watch_list", "extract_schema", "warc_replay", "graph_search"}.issubset(tool_names)

        # 4. tools/call returns structuredContent
        req_call = urllib.request.Request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "wsc_ping", "arguments": {"echo": "mcp25"}}}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req_call, timeout=3) as resp:
            call_body = json.loads(resp.read().decode("utf-8"))
        assert call_body["result"]["structuredContent"]["echo"] == "mcp25"

        # 5. SEP-1686 tasks/create idempotency deduplicates retries (#3394 mitigation)
        task_req = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tasks/create",
            "params": {"tool": "wsc_ping", "arguments": {"echo": "durable"}, "idempotency_key": "idem-xyz-1"},
        }
        req_t1 = urllib.request.Request(f"{base}/mcp", data=json.dumps(task_req).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req_t1, timeout=3) as resp:
            t1 = json.loads(resp.read().decode("utf-8"))["result"]
        req_t2 = urllib.request.Request(f"{base}/mcp", data=json.dumps(task_req).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req_t2, timeout=3) as resp:
            t2 = json.loads(resp.read().decode("utf-8"))["result"]
        assert t1["task_id"] == t2["task_id"]

        # 6. Read-only /ui explorer serves 200 HTML
        with urllib.request.urlopen(f"{base}/ui", timeout=3) as resp:
            assert resp.status == 200
            assert "WebSearchCrawl" in resp.read().decode("utf-8")
    finally:
        d.stop()
