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

    # Native LanceDB Rust hybrid search (ANN + Tantivy n-gram FTS + RRFReranker) must match CJK substring AND preserved long tail!
    cjk_hit = ms.search("内存溢出", limit=3, rerank=False)
    assert cjk_hit["ok"] and cjk_hit["reranker"] == "lancedb_native_hybrid_rrf"
    assert cjk_hit["results"][0]["url"] == "https://docs.example.org/k8s"
    tail_hit = ms.search(long_tail, limit=3, rerank=False)
    assert any(long_tail in r["text"] for r in tail_hit["results"])

    # Re-ingesting shorter content must delete stale orphan chunks for the same URL and native optimize() compacts cleanly
    r2 = ms.ingest(url="https://docs.example.org/k8s", title="K8s", markdown="Short updated guide.")
    assert r2["chunks"] == 1 and ms.stats()["passages"] == 1
    assert ms.optimize()["ok"] is True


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


def test_hishel_rfc9111_cache_protego_robots_domain_affinity_and_watch(tmp_path: Path):
    from wsc.cache import (
        cached_http_get,
        check_robots_txt,
        get_preferred_engine,
        record_domain_affinity,
        watch_add,
        watch_list,
        watch_update,
    )

    hdb = tmp_path / "hishel.db"
    calls = [0]

    def _send_ok(req_hdrs: dict[str, str]):
        calls[0] += 1
        return 200, {"content-type": "text/html", "cache-control": "public, max-age=120", "etag": '"v1"'}, b"<h1>RFC9111</h1>"

    st1, _, b1, m1 = cached_http_get("https://docs.example.org/api", headers={"Accept": "text/html"}, send_raw=_send_ok, db_path=hdb)
    st2, _, b2, m2 = cached_http_get("https://docs.example.org/api", headers={"Accept": "text/html"}, send_raw=_send_ok, db_path=hdb)
    assert st1 == 200 and st2 == 200 and b1 == b2 == b"<h1>RFC9111</h1>"
    assert calls[0] == 1 and m1["cache_hit"] is False and m2["cache_hit"] is True and m2["cache_backend"] == "hishel_rfc9111"

    # Content-Signal: ai-input=no must force RFC 9111 no-store
    ns_calls = [0]

    def _send_nostore(req_hdrs: dict[str, str]):
        ns_calls[0] += 1
        return 200, {"content-type": "text/html", "content-signal": "ai-input=no"}, b"private"

    cached_http_get("https://docs.example.org/noai", headers={}, send_raw=_send_nostore, db_path=hdb)
    cached_http_get("https://docs.example.org/noai", headers={}, send_raw=_send_nostore, db_path=hdb)
    assert ns_calls[0] == 2

    # Official Scrapy protego RFC 9309 robots.txt
    robots_txt = "User-agent: *\nDisallow: /admin/\nAllow: /docs/\nSitemap: https://docs.example.org/sitemap.xml\n"
    rb_deny = check_robots_txt("https://docs.example.org/admin/secret", lambda u: robots_txt)
    rb_ok = check_robots_txt("https://docs.example.org/docs/start", lambda u: robots_txt)
    assert rb_deny["allowed"] is False and rb_ok["allowed"] is True
    assert "https://docs.example.org/sitemap.xml" in rb_ok["sitemaps"]

    db = tmp_path / "cache.db"
    record_domain_affinity("https://protected.example.org/page", "obscura", db_path=db)
    assert get_preferred_engine("https://protected.example.org/other", db_path=db) == "obscura"

    watch_add("https://docs.example.org/changelog", label="Changelog", db_path=db)
    assert any(w["label"] == "Changelog" for w in watch_list(db_path=db))
    u1 = watch_update("https://docs.example.org/changelog", markdown="v1.0 release", db_path=db)
    assert u1["change_status"] == "new" and u1["changed"] is False
    u2 = watch_update("https://docs.example.org/changelog", markdown="v1.0 release", db_path=db)
    assert u2["change_status"] == "same" and u2["changed"] is False
    u3 = watch_update("https://docs.example.org/changelog", markdown="v2.0 breaking change", db_path=db)
    assert u3["change_status"] == "changed" and u3["changed"] is True and "+v2.0 breaking change" in u3["diff_preview"]


def test_katex_edge_markdown_content_signals_and_live_uia_resolution(monkeypatch, tmp_path: Path):
    from wsc import desktop as desktop_mod
    from wsc import fetch as fetch_mod

    # KaTeX LaTeX formula preservation before html-to-markdown
    katex_html = (
        '<html><body><p>Energy: <span class="katex"><span class="katex-mathml">'
        '<math><semantics><annotation encoding="application/x-tex">E = mc^2</annotation></semantics></math>'
        '</span><span class="katex-html">Emc2</span></span></p></body></html>'
    )
    _, md, _ = fetch_mod.html_to_md(katex_html, "https://math.example.org/")
    assert "$E = mc^2$" in md

    # Cloudflare Content-Signal + X-Robots-Tag + Vary: RSC
    sig = fetch_mod.parse_content_signals({"Content-Signal": "ai-input=no", "Vary": "RSC, Accept-Encoding"})
    assert sig["allow_cache"] is False and sig["vary_rsc"] is True
    sig_ok = fetch_mod.parse_content_signals({"Cache-Control": "public, max-age=60"})
    assert sig_ok["allow_cache"] is True

    # Edge Markdown YAML frontmatter + RFC 8288 same-origin alternate link
    title, clean = fetch_mod._parse_edge_markdown("---\ntitle: Edge Guide\n---\n\nBody text.")
    assert title == "Edge Guide" and clean == "Body text."
    assert fetch_mod._find_alternate_markdown_url('</guide.md>; rel="alternate"; type="text/markdown"', "https://docs.example.org/guide") == "https://docs.example.org/guide.md"
    assert fetch_mod._find_alternate_markdown_url('<https://evil.other/x.md>; rel="alternate"; type="text/markdown"', "https://docs.example.org/guide") == ""
    assert "page.snapshot" in fetch_mod._EGO_WORKER_JS

    # Anti-bot module detachment
    monkeypatch.setenv("WSC_DISABLE_MODULES", "browser_antibot")
    assert "detached" in fetch_mod.fetch("https://example.org", engine="cloakbrowser").error.lower()
    assert "detached" in fetch_mod.fetch("https://example.org", engine="camoufox").error.lower()

    # CuaDriver live UIA tree search takes precedence over GPU vision (0 GPU)
    tree = {"windows": [{"children": [{"name": "Save Report", "bounds": {"x": 100, "y": 200, "width": 80, "height": 40}}]}]}
    uia_hit = desktop_mod._search_uia_tree(tree, "save report")
    assert uia_hit is not None and uia_hit["x"] == 140 and uia_hit["y"] == 220

    monkeypatch.delenv("CUA_DRIVER_DISABLED", raising=False)
    monkeypatch.setattr(desktop_mod, "is_module_enabled", lambda m: True)
    monkeypatch.setattr(desktop_mod, "query_cua_uia", lambda desc, **kw: {"found": True, "x": 140, "y": 220, "matched_label": "save report"})
    res = desktop_mod.resolve_click_target(uia_match=None, screenshot_path=None, target_description="Save Report", width=1920, height=1080, app="Notepad")
    assert res["source"] == "cua_driver_uia" and res["x"] == 140 and res["y"] == 220
