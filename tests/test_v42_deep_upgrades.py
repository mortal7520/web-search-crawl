"""Comprehensive tests for v4.2 deep cross-session upgrades:
- L2: RSC Flight parser, Lexbor HTML tables, row-scoped CSS extraction, Crawlee SessionPool lifecycle, /llms.txt shard expansion, Shadow API auto-replay
- L3: Zero-key first-party arXiv Atom XML parser, ASCII off-language CJK spam gate, intent-aware vertical boosts
- L4c: Offline WARC golden-fixture contracts, provenance.json SPDX audit
- L5: Warm loopback daemon (Bearer auth, serialized /run with cwd, idle auto-exit, shutdown), 3-bucket canary drift triage, MCP large-output spill
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest


def test_parse_rsc_flight_and_tables_and_row_scoped_css() -> None:
    from wsc.fetch.distill import extract_css, extract_tables, parse_rsc_flight

    t_line = "React Server Components stream structured content without launching Chromium."
    flight = "\n".join([
        '0:["$","div",null,{"className":"p-4","children":"Welcome to the Next.js Server Component documentation guide"}]',
        f"1:T{len(t_line.encode('utf-8')):x},{t_line}",
        '2:["$L1","/_next/static/chunks/app.js"]',
    ])
    parsed = parse_rsc_flight(flight)
    assert "Next.js Server Component documentation guide" in parsed
    assert "without launching Chromium" in parsed
    assert "/_next/static/chunks/app.js" not in parsed

    html = """
    <html><body>
      <table>
        <thead><tr><th>Engine</th><th>License</th></tr></thead>
        <tbody>
          <tr><td>LanceDB</td><td>Apache-2.0</td></tr>
          <tr><td>Scrapling</td><td>BSD-3-Clause</td></tr>
        </tbody>
      </table>
      <div class="card"><span class="name">Alpha</span><span class="price">$10</span></div>
      <div class="card"><span class="name">Beta</span></div>
      <div class="card"><span class="name">Gamma</span><span class="price">$30</span></div>
    </body></html>
    """
    tables = extract_tables(html)
    assert len(tables) == 1
    assert tables[0]["headers"] == ["Engine", "License"]
    assert tables[0]["rows"][0] == ["LanceDB", "Apache-2.0"]
    assert "| Engine | License |" in tables[0]["markdown"]

    rows = extract_css(html, selectors={"name": ".name", "price": ".price"}, base_selector=".card")
    assert isinstance(rows, list)
    assert len(rows) == 3
    assert rows[0] == {"name": "Alpha", "price": "$10"}
    assert rows[1] == {"name": "Beta", "price": ""}
    assert rows[2] == {"name": "Gamma", "price": "$30"}


def test_crawlee_session_pool_retires_on_max_uses_and_error() -> None:
    from wsc.fetch.http import _SessionPool

    pool = _SessionPool(max_size=4, max_uses=2, max_age_sec=60.0)
    try:
        with pool.borrow() as (s1, _):
            id1 = id(s1)
        with pool.borrow() as (s2, _):
            assert id(s2) == id1
        # After 2nd use (max_uses=2), session is retired instead of returned
        assert pool.stats()["retired"] >= 1
        assert pool.stats()["pooled"] == 0

        with pool.borrow() as (s3, mark_retire):
            assert id(s3) != id1
            mark_retire()
        assert pool.stats()["pooled"] == 0
        assert pool.stats()["retired"] >= 2
    finally:
        pool.close_all()


def test_discover_llms_txt_same_origin_shards_and_ssrf_block() -> None:
    from wsc.fetch.http import discover_llms_txt
    from wsc.kernel.models import Page

    blocked = discover_llms_txt("http://127.0.0.1/llms.txt")
    assert not blocked["ok"]

    def _fake_http(url: str, **kw):
        if url.endswith("/llms.txt"):
            md = "# Docs\n- [Guide](/_llms/guide.txt)\n- [Evil](https://evil.example.net/_llms/x.txt)\n- [API](/docs/api.md)"
            return Page(url=url, status=200, engine="http", markdown=md, text=md)
        if url.endswith("/llms-full.txt"):
            return Page(url=url, status=404, engine="http", error="HTTP 404")
        return Page(url=url, status=200, engine="http", markdown=f"# Content for {url}", text=f"# Content for {url}")

    with (
        mock.patch("wsc.fetch.http.validate_public_url", side_effect=lambda u, **kw: (u, ["93.184.216.34"])),
        mock.patch("wsc.fetch.http.fetch_http", side_effect=_fake_http),
    ):
        res = discover_llms_txt("docs.example.org", max_shards=5)
    assert res["ok"] is True
    assert res["llms_txt_found"] is True
    urls = [x["url"] for x in res["links"]]
    assert "https://docs.example.org/_llms/guide.txt" in urls
    assert "https://docs.example.org/docs/api.md" in urls
    assert not any("evil.example.net" in u for u in urls)
    assert len(res["shards"]) == 2


def test_router_shadow_api_mode_and_fallback() -> None:
    from wsc.fetch.router import fetch

    with (
        mock.patch("wsc.fetch.router.validate_public_url", return_value=("https://api.example.org/items", ["93.184.216.34"])),
        mock.patch(
            "wsc.fetch.shadow_api.replay_shadow_api",
            return_value={"ok": True, "url": "https://api.example.org/v1/items", "status": 200, "elapsed_ms": 12.3, "data": {"items": [1, 2]}},
        ),
    ):
        pg = fetch("https://api.example.org/items", engine="shadow", archive=False)
    assert pg.ok()
    assert pg.engine == "shadow_api:http_replay"
    assert '"items"' in pg.markdown


def test_arxiv_atom_parser_and_english_cjk_spam_gate() -> None:
    from wsc.search.providers import clean_rows, parse_arxiv_atom

    atom = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/1706.03762v7</id>
        <published>2017-06-12T17:57:34Z</published>
        <title>Attention Is All You Need</title>
        <summary>We propose the Transformer, a model architecture eschewing recurrence.</summary>
        <author><name>Ashish Vaswani</name></author>
      </entry>
    </feed>"""
    rows = parse_arxiv_atom(atom, query="transformer attention")
    assert len(rows) == 1
    assert rows[0]["title"] == "Attention Is All You Need"
    assert rows[0]["source"] == "firstparty:arxiv"
    assert "Ashish Vaswani" in rows[0]["snippet"]

    mixed = [
        {"title": "无关中文广告推广全网最低价立即点击查看详情", "url": "https://random-promo.example.com/ad", "snippet": "全场五折优惠活动限时抢购不要错过"},
        {"title": "Sogou Spam", "url": "https://www.sogou.com/web?query=rust", "snippet": "rust"},
        {"title": "Rust HTTP Client Docs", "url": "https://docs.rs/wreq", "snippet": "Async Rust HTTP client library"},
    ]
    cleaned = clean_rows(mixed, query="rust http client", source="openserp:bing", platform="web")
    assert len(cleaned) == 1
    assert cleaned[0]["url"] == "https://docs.rs/wreq"


def test_offline_warc_contract_and_provenance_audit(tmp_path: Path) -> None:
    from wsc.governance.audit import run_provenance_audit
    from wsc.governance.contracts import run_warc_contract
    from wsc.kernel.archive import write_response

    warc = tmp_path / "fixture.warc.gz"
    write_response(warc, url="https://example.org/doc", status=200, body=b"<html><h1>Golden Fixture</h1><p>Verified OK</p></html>")

    ok_res = run_warc_contract(warc, target_url="https://example.org/doc", expected_status=200, require_substrings=["Golden Fixture"], forbid_substrings=["Cloudflare"])
    assert ok_res["ok"] is True
    assert ok_res["status"] == 200

    bad_res = run_warc_contract(warc, target_url="https://example.org/doc", expected_status=200, require_substrings=["MissingText"])
    assert bad_res["ok"] is False
    assert "MissingText" in bad_res["missing_substrings"]

    prov_ok = run_provenance_audit()
    assert prov_ok["ok"] is True
    assert prov_ok["engines"] >= 10

    bad_repo = tmp_path / "bad_repo"
    bad_repo.mkdir()
    (bad_repo / "provenance.json").write_text(
        json.dumps({"schema_version": "4.2", "spdx_allowlist": ["MIT"], "oss_engines": [{"module": "evil", "spdx": "AGPL-3.0-only"}]}),
        encoding="utf-8",
    )
    prov_bad = run_provenance_audit(repo=bad_repo)
    assert prov_bad["ok"] is False
    assert prov_bad["violations"]


def test_canary_3_bucket_triage() -> None:
    from wsc.kernel.models import Page
    from wsc.surfaces.canary import BUCKET_NETWORK, BUCKET_SELECTOR, run_canary

    ok_page = Page(url="https://example.org", status=200, engine="http", html="<html><body><p>This domain is for use in documentation examples without needing permission.</p></body></html>", markdown="This domain is for use in documentation examples without needing permission.")
    r_ok = run_canary(fetch_fn=lambda _u: ok_page)
    assert r_ok["ok"] is True

    waf_page = Page(url="https://example.org", status=403, engine="http", html="Just a moment...", markdown="Just a moment...", error="HTTP 403")
    r_waf = run_canary(fetch_fn=lambda _u: waf_page)
    assert r_waf["ok"] is False
    assert "http_distill_selector" in r_waf["buckets"][BUCKET_NETWORK]

    dom_page = Page(url="https://example.org", status=200, engine="http", html="<html><body><div>Changed layout without paragraph</div></body></html>", markdown="Changed layout without paragraph that is longer than forty characters.")
    r_dom = run_canary(fetch_fn=lambda _u: dom_page)
    assert r_dom["ok"] is False
    assert "http_distill_selector" in r_dom["buckets"][BUCKET_SELECTOR]


def test_mcp_large_output_spill(tmp_path: Path) -> None:
    from wsc.surfaces.mcp_crawl import _spill_large_result

    big = {"url": "https://example.org", "status": 200, "markdown": "A" * 5000, "html": "<p>" + "B" * 5000 + "</p>"}
    with mock.patch("wsc.kernel.config.OUT_DIR", tmp_path):
        out = json.loads(_spill_large_result("crawl_fetch", big, max_chars=800))
    assert out["spilled"] is True
    assert Path(out["output_file"]).is_file()
    assert len(out["markdown_preview"]) <= 800
    assert "html" not in out


def test_warm_daemon_auth_run_and_idle_exit(tmp_path: Path) -> None:
    from wsc.surfaces.daemon import daemon_status, serve_daemon, stop_daemon

    state_file = tmp_path / "daemon.json"
    t = threading.Thread(target=serve_daemon, kwargs={"port": 0, "idle_sec": 8.0, "state_file": state_file}, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not state_file.is_file():
            time.sleep(0.05)
        assert state_file.is_file()
        raw_state = json.loads(state_file.read_text(encoding="utf-8"))
        port, token = raw_state["port"], raw_state["token"]

        # 1. Unauthenticated request must fail 401
        req_no_auth = urllib.request.Request(f"http://127.0.0.1:{port}/health", method="GET")
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(req_no_auth, timeout=2.0)
        assert ei.value.code == 401

        # 2. daemon_status must succeed and NEVER leak the auth token
        st = daemon_status(state_file=state_file)
        assert st["running"] is True
        assert "token" not in st

        # 3. Authenticated /run executes `platforms` cleanly in-process
        payload = json.dumps({"argv": ["platforms"], "cwd": str(tmp_path)}).encode("utf-8")
        req_run = urllib.request.Request(
            f"http://127.0.0.1:{port}/run",
            data=payload,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_run, timeout=5.0) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        assert body["rc"] == 0
        assert "github" in body["stdout"]

        # 4. Graceful shutdown removes state file
        res_stop = stop_daemon(state_file=state_file)
        assert res_stop["stopped"] is True
        t.join(timeout=4.0)
        assert not t.is_alive()
        assert not state_file.is_file()
    finally:
        if t.is_alive():
            stop_daemon(state_file=state_file)
            t.join(timeout=3.0)


def test_adversarial_regressions_rsc_tables_css_llms_shadow_mcp_audit(tmp_path: Path) -> None:
    from wsc.fetch.distill import distill_response, extract_css, extract_tables, parse_rsc_flight
    from wsc.fetch.http import discover_llms_txt
    from wsc.fetch.shadow_api import replay_shadow_api, save_shadow_routes
    from wsc.governance.audit import run_provenance_audit
    from wsc.governance.contracts import run_warc_contract
    from wsc.kernel.archive import write_response
    from wsc.kernel.models import Page
    from wsc.surfaces.canary import BUCKET_NETWORK, run_canary
    from wsc.surfaces.mcp_crawl import _check_mcp_local_path

    # 1. text/x-component passthrough + multi-line T chunk + CJK RSC text
    t_body = "Line one of multi-line RSC chunk.\nLine two preserved verbatim."
    raw_flight = f'0:T{len(t_body.encode("utf-8")):x},{t_body}\n1:["$","p",null,{{"children":"这是一个中文服务端组件段落测试内容"}}]\n'
    _, clean_body, _, _ = distill_response(raw_flight, content_type="text/x-component; charset=utf-8")
    assert clean_body == raw_flight.strip()
    parsed = parse_rsc_flight(clean_body)
    assert "Line two preserved verbatim." in parsed
    assert "这是一个中文服务端组件段落测试内容" in parsed

    # 2. Nested HTML table does not duplicate & pipe stays unescaped in JSON rows
    nested_html = """
    <table>
      <tr><th>Col A</th><th>Col B</th></tr>
      <tr><td>a|b</td><td><table><tr><td>inner1</td><td>inner2</td></tr></table></td></tr>
    </table>
    """
    tbls = extract_tables(nested_html)
    assert len(tbls) == 2
    assert tbls[0]["rows"][0][0] == "a|b"
    assert r"a\|b" in tbls[0]["markdown"]
    assert len(tbls[0]["rows"]) == 1

    # 3. extract_css captures nested <b> text and does NOT leak raw HTML on empty tags
    css_html = '<div class="row"><span class="t">Hello <b>World</b></span><span class="e"></span></div>'
    rec = extract_css(css_html, selectors={"t": ".t", "e": ".e"}, base_selector=".row")
    assert rec == [{"t": "Hello World", "e": ""}]

    # 4. discover_llms_txt rejects HTML soft-404 responses
    with (
        mock.patch("wsc.fetch.http.validate_public_url", side_effect=lambda u, **kw: (u, ["93.184.216.34"])),
        mock.patch(
            "wsc.fetch.http.fetch_http",
            return_value=Page(url="https://spa.example.org/llms.txt", status=200, engine="http", html="<html><body>404</body></html>", markdown="404 Not Found Page Content", meta={"content_type": "text/html"}),
        ),
    ):
        soft404 = discover_llms_txt("spa.example.org")
    assert soft404["ok"] is False
    assert soft404["llms_txt_found"] is False

    # 5. Shadow API exact_path refuses unrelated path on same host
    db = tmp_path / "shadow.db"
    save_shadow_routes([{"host": "api.example.org", "method": "GET", "path_template": "/v1/posts/{id}", "sample_url": "https://api.example.org/v1/posts/42"}], db_path=db)
    mismatch = replay_shadow_api("https://api.example.org/other/page", exact_path=True, db_path=db)
    assert mismatch["ok"] is False

    # 6. provenance audit enforces spdx_allowlist (rejects PROPRIETARY)
    bad_repo = tmp_path / "prop_repo"
    bad_repo.mkdir()
    (bad_repo / "provenance.json").write_text(
        json.dumps({"schema_version": "4.2", "spdx_allowlist": ["MIT"], "oss_engines": [{"module": "x", "upstream": ["org/x@1.0"], "spdx": "PROPRIETARY"}]}),
        encoding="utf-8",
    )
    assert run_provenance_audit(repo=bad_repo)["ok"] is False

    # 7. WARC contract selects latest appended record and handles corrupt WARC without raising
    warc = tmp_path / "multi.warc.gz"
    write_response(warc, url="https://example.org/p", status=200, body=b"old_version_body")
    write_response(warc, url="https://example.org/p", status=200, body=b"new_version_body")
    assert run_warc_contract(warc, target_url="https://example.org/p", require_substrings=["new_version_body"])["ok"] is True
    corrupt = tmp_path / "corrupt.warc.gz"
    corrupt.write_bytes(b"not-a-valid-warc-gzip-stream")
    assert run_warc_contract(corrupt)["ok"] is False

    # 8. Canary catches fetch exceptions into NETWORK_OR_WAF_DRIFT & passes edge-markdown
    def _boom(_u: str):
        raise RuntimeError("socket timeout")

    r_err = run_canary(fetch_fn=_boom)
    assert r_err["ok"] is False
    assert "http_distill_selector" in r_err["buckets"][BUCKET_NETWORK]

    edge_pg = Page(url="https://example.org", status=200, engine="http", html="", markdown="# Example Domain\nThis domain is for use in documentation examples without needing permission.", meta={"edge_markdown": True})
    assert run_canary(fetch_fn=lambda _u: edge_pg)["ok"] is True

    # 9. MCP path guard blocks daemon token files
    p, err = _check_mcp_local_path(str(tmp_path / "daemon.win.json"))
    assert p is None and "blocked_path" in err

