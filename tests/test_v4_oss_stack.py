"""Comprehensive v4.0 OSS-first tests: official Rust tach + check-external, License Firewall, SSRF, LanceDB CJK FTS, Scrapling/Crawl4AI/HAR/rensa/warcio, scripts bridges, and MCP proxy."""

from __future__ import annotations

import importlib.util
import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_official_rust_tach_internal_and_external_and_license_firewall():
    from wsc.audit import is_license_compliant, run_license_audit, run_tach_check

    tach_res = run_tach_check(ROOT)
    assert tach_res["ok"] is True, f"tach check/check-external failed: {tach_res}"

    assert is_license_compliant("MIT") is True
    assert is_license_compliant("Apache-2.0") is True
    assert is_license_compliant("MIT OR GPL-3.0-only") is True
    assert is_license_compliant("GNU Affero General Public License v3 (AGPLv3)") is False
    assert is_license_compliant("OSI Approved | GNU General Public License v3 (GPLv3)") is False
    assert is_license_compliant("EPL-2.0") is False
    assert is_license_compliant("GNU General Public License") is False
    assert is_license_compliant("CC-BY-NC-4.0") is False

    lic = run_license_audit()
    assert lic["ok"] is True, f"Blocked licenses found: {lic['blocked']}"


def test_ssrf_guard_blocks_rebinding_and_private_targets(monkeypatch):
    from wsc.net_guard import NetGuardError, is_tailnet_cgnat_url, strip_cross_origin_headers, validate_public_url

    for bad in (
        "http://127.0.0.1:8080/x",
        "http://[::ffff:127.0.0.1]/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.goog/computeMetadata/v1/",
        "http://user:pass@example.org/",
        "file:///etc/passwd",
    ):
        with pytest.raises(NetGuardError):
            validate_public_url(bad)

    ips = iter(["93.184.216.34", "127.0.0.1"])
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(ips), p))])
    _, first = validate_public_url("https://rebind.example.test/")
    assert first == ["93.184.216.34"]
    with pytest.raises(NetGuardError):
        validate_public_url("https://rebind.example.test/")

    hdrs = {"Authorization": "Bearer secret", "X-API-Key": "k", "X-Auth-Token": "t", "Cookie": "a=1", "Accept": "text/html"}
    clean = strip_cross_origin_headers(hdrs, ("https", "b.example", 443), ("https", "a.example", 443))
    assert clean == {"Accept": "text/html"}
    assert is_tailnet_cgnat_url("http://100.112.161.6:8888") is True
    assert is_tailnet_cgnat_url("http://127.0.0.1:8888") is False


def test_declarative_detachment_and_auto_403_escalation(monkeypatch):
    from wsc import fetch as fetch_mod
    from wsc.config import is_module_enabled
    from wsc.desktop import resolve_click_target

    monkeypatch.setenv("WSC_DISABLE_MODULES", "browser_obscura,browser_cf")
    assert is_module_enabled("browser_obscura") is False
    assert is_module_enabled("browser_cf") is False

    p_cf = fetch_mod.fetch("https://example.org", engine="cf")
    assert not p_cf.ok() and "detached" in p_cf.error.lower()

    monkeypatch.setenv("CUA_DRIVER_DISABLED", "1")
    hit = resolve_click_target(uia_match=None, screenshot_path=None, target_description="OK", width=800, height=600)
    assert hit["source"] == "detached" and hit["found"] is False

    # Regression for P1-2: a 2500-char HTTP 403 block page must yield to a shorter valid fallback page!
    monkeypatch.delenv("WSC_DISABLE_MODULES", raising=False)
    monkeypatch.setattr(fetch_mod, "validate_public_url", lambda u, **kw: (u, ["93.184.216.34"]))
    monkeypatch.setattr(
        fetch_mod,
        "_fetch_http",
        lambda u, **kw: fetch_mod.Page(url=u, status=403, engine="http", markdown="Access Denied " * 200, error="HTTP 403"),
    )
    monkeypatch.setattr(
        fetch_mod,
        "_fetch_obscura",
        lambda u, **kw: fetch_mod.Page(url=u, status=200, engine="obscura", markdown="Real clean article body." * 20),
    )
    res = fetch_mod.fetch("https://protected.example.org/post", engine="auto")
    assert res.ok() and res.engine == "obscura" and "Real clean article" in res.markdown


def test_lancedb_cjk_ngram_fts_no_truncation_and_orphan_cleanup(tmp_path: Path):
    from wsc.memory import MemoryStore

    ms = MemoryStore(tmp_path / "lancedb")
    long_tail = "TAIL_SENTINEL_MARKER_999"
    long_doc = ("微服务架构容器内存溢出排查指南。" * 90) + long_tail
    r1 = ms.ingest(url="https://docs.example.org/k8s", title="K8s", markdown=long_doc)
    assert r1["ok"] and r1["chunks"] >= 2

    # Native LanceDB Tantivy n-gram FTS must match CJK substring AND preserved long tail!
    cjk_hit = ms.search("内存溢出", limit=3, rerank=False)
    assert cjk_hit["ok"] and cjk_hit["results"][0]["url"] == "https://docs.example.org/k8s"
    tail_hit = ms.search(long_tail, limit=3, rerank=False)
    assert any(long_tail in r["text"] for r in tail_hit["results"])

    # Re-ingesting shorter content must delete stale orphan chunks for the same URL
    r2 = ms.ingest(url="https://docs.example.org/k8s", title="K8s", markdown="Short updated guide.")
    assert r2["chunks"] == 1 and ms.stats()["passages"] == 1


def test_oss_extractors_hydration_crawl4ai_schema_har_rensa_cjk_and_warcio(tmp_path: Path):
    from wsc.extract import compile_har_routes, extract_crawl4ai_schema, extract_css
    from wsc.fetch import html_to_md
    from wsc.search import deduplicate
    from wsc.warc import replay_url, write_response

    html = "<html><head><title>Demo</title></head><body><nav>Menu</nav><h1>Hello OSS</h1><div class='card'><span class='t'>Item A</span></div><a href='/docs'>Docs</a></body></html>"
    title, md, links = html_to_md(html, "https://example.org/")
    assert title == "Demo" and "Hello OSS" in md and "Menu" not in md and "https://example.org/docs" in links

    # Hydration fallback for __NEXT_DATA__
    next_html = '<html><body><div id="__next"></div><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"body":"Server rendered hydration content extracted without launching a headless browser."}}}</script></body></html>'
    _, h_md, _ = html_to_md(next_html, "https://next.example.org/")
    assert "Server rendered hydration content" in h_md

    # Scrapling CSS + Crawl4AI JsonCssExtractionStrategy
    fields = extract_css(html, selectors={"heading": "h1"}, url="https://example.org/")
    assert fields["heading"] == ["Hello OSS"]
    recs = extract_crawl4ai_schema(html, {"name": "cards", "baseSelector": ".card", "fields": [{"name": "t", "selector": ".t", "type": "text"}]})
    assert recs and recs[0]["t"] == "Item A"

    # HAR 1.2 Shadow API compilation
    har = tmp_path / "cap.har"
    har.write_text(json.dumps({"log": {"entries": [
        {"request": {"method": "GET", "url": "https://api.example.org/v1/items/123456"}, "response": {"status": 200, "content": {"mimeType": "application/json"}}},
        {"request": {"method": "GET", "url": "https://api.example.org/v1/items/789012"}, "response": {"status": 200, "content": {"mimeType": "application/json"}}},
    ]}}), encoding="utf-8")
    routes = compile_har_routes(har)
    assert len(routes) == 1 and routes[0]["path_template"] == "/v1/items/{id}"

    # Rust rensa CJK near-duplicate dedup
    deduped = deduplicate([
        {"title": "微服务架构容器内存溢出排查完整指南", "url": "https://a.example.org/1", "snippet": "生产环境容器触发内存限制退出码排查方法总结"},
        {"title": "微服务架构容器内存溢出排查完整指南", "url": "https://b.example.org/1", "snippet": "生产环境容器触发内存限制退出码排查方法总结"},
        {"title": "意大利面食谱大全", "url": "https://c.example.org/2", "snippet": "水开加盐煮面八分钟配橄榄油罗勒"},
    ])
    assert len(deduped) == 2

    # Official warcio round-trip with proper HTTP status phrase
    warc_file = tmp_path / "sample.warc.gz"
    write_response(warc_file, url="https://example.org/missing", status=404, body=b"Not Found Body")
    w_recs = replay_url(warc_file, target_url="https://example.org/missing")
    assert len(w_recs) == 1 and w_recs[0]["status"] == 404 and "Not Found Body" in w_recs[0]["body"]


def test_gpu_vision_loopback_and_host_scripts_import_cleanly(tmp_path: Path):
    from wsc.desktop import resolve_click_target
    from wsc.gpu import VulkanSidecar

    img = tmp_path / "s.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    with pytest.raises(ValueError, match="loopback"):
        VulkanSidecar(base_url="https://remote.example.org").locate_ui_element(img, "Submit", width=800, height=600)

    uia = resolve_click_target(uia_match={"found": True, "x": 42, "y": 84}, screenshot_path=img, target_description="Submit", width=800, height=600)
    assert uia["source"] == "uia" and uia["x"] == 42 and uia["y"] == 84

    # Verify all 4 live host bridge scripts import cleanly with zero deleted `core.*` refs
    for name in ("github_mcp_wrapper.py", "remote_mcp_stdio.py", "opencli_wrapper.py", "twitter_wrapper.py"):
        p = ROOT / "scripts" / name
        spec = importlib.util.spec_from_file_location(p.stem, p)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)


def test_official_mcp_servers_and_v4_node_core_proxy():
    from wsc.mcp_server import mcp as wsc_mcp

    ar_root = str(ROOT / "search" / "agent-reach")
    if ar_root not in sys.path:
        sys.path.insert(0, ar_root)
    from agent_reach.integrations.mcp_server import mcp as ar_mcp

    assert wsc_mcp.name == "web-search-crawl"
    assert ar_mcp.name == "agent-reach"

    if node := shutil.which("node"):
        mock_js = (
            "process.stdin.setEncoding('utf8');"
            "process.stdin.on('data', d => {"
            "  const m = JSON.parse(d.trim());"
            "  if (m.method === 'tools/list') console.log(JSON.stringify({jsonrpc:'2.0',id:m.id,result:{tools:["
            "    {name:'crawl_fetch'},{name:'crawl_site'},{name:'crawl_search'},{name:'crawl_doc'},{name:'crawl_memory_search'},{name:'crawl_doctor'},{name:'crawl_vision_locate'}"
            "  ]}}));"
            "});"
        )
        proc = subprocess.run(
            [node, str(ROOT / "wsc" / "mcp_proxy.mjs"), "--profile", "core", "--", node, "-e", mock_js],
            input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert proc.returncode == 0
        names = [t["name"] for t in json.loads(proc.stdout.strip().splitlines()[0])["result"]["tools"]]
        assert names == ["crawl_fetch", "crawl_site", "crawl_search", "crawl_doc", "crawl_memory_search", "crawl_doctor"]
