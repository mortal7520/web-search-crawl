"""L2 Fetch, Distillation, Browser SSRF (`page_setup`), Proxy Enforcement, WAF Escalation, and Shadow API tests."""

from __future__ import annotations

import inspect
import json
from pathlib import Path


def test_distill_preserves_json_plaintext_katex_and_blocks_https_downgrade():
    from wsc.fetch.distill import (
        distill_response,
        find_alternate_markdown_url,
        html_to_md,
        is_waf_challenge_shell,
        parse_content_signals,
        parse_edge_markdown,
    )

    # JSON with angle brackets must NOT be mangled by selectolax!
    raw_json = json.dumps({"tag": "<script>keep_me</script>", "val": "_a*b_"})
    _, out_j, _, is_edge = distill_response(raw_json, content_type="application/json; charset=utf-8", base_url="https://api.example.org/x")
    assert is_edge is False and "<script>keep_me</script>" in out_j and json.loads(out_j)["val"] == "_a*b_"

    # Plaintext robots.txt / llms.txt preserved verbatim
    raw_txt = "# Docs\nUser-agent: *\nDisallow: /<secret>\n"
    title_t, out_t, _, _ = distill_response(raw_txt, content_type="text/plain", base_url="https://example.org/llms.txt")
    assert title_t == "Docs" and "/<secret>" in out_t

    # KaTeX LaTeX formula preservation
    katex_html = (
        '<html><body><p>Energy: <span class="katex"><span class="katex-mathml">'
        '<math><semantics><annotation encoding="application/x-tex">E = mc^2</annotation></semantics></math>'
        '</span><span class="katex-html">Emc2</span></span></p></body></html>'
    )
    _, md, _ = html_to_md(katex_html, "https://math.example.org/")
    assert "$E = mc^2$" in md

    # Hydration fallback for __NEXT_DATA__
    next_html = '<html><body><div id="__next"></div><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"body":"Server rendered hydration content extracted without launching a headless browser."}}}</script></body></html>'
    _, h_md, _ = html_to_md(next_html, "https://next.example.org/")
    assert "Server rendered hydration content" in h_md

    # RFC 8288 alternate markdown: same scheme+netloc OK, HTTPS->HTTP downgrade BLOCKED!
    assert find_alternate_markdown_url('</guide.md>; rel="alternate"; type="text/markdown"', "https://docs.example.org/guide") == "https://docs.example.org/guide.md"
    assert find_alternate_markdown_url('<http://docs.example.org/guide.md>; rel="alternate"; type="text/markdown"', "https://docs.example.org/guide") == ""
    assert find_alternate_markdown_url('<https://evil.other/x.md>; rel="alternate"; type="text/markdown"', "https://docs.example.org/guide") == ""

    # Edge Markdown + Content-Signal + WAF shell detection
    t_edge, b_edge = parse_edge_markdown("---\ntitle: Edge Guide\n---\n\nBody text.")
    assert t_edge == "Edge Guide" and b_edge == "Body text."
    sig = parse_content_signals({"Content-Signal": "ai-input=no", "Vary": "RSC"})
    assert sig["allow_cache"] is False and sig["vary_rsc"] is True
    assert is_waf_challenge_shell(200, "<title>Just a moment...</title>", "Just a moment... Enable JavaScript and cookies to continue.") is True
    assert is_waf_challenge_shell(200, "<h1>Real Article</h1>", "Real content " * 30) is False


def test_scrapling_uses_pre_nav_page_setup_and_proxy_enforcement(monkeypatch):
    from wsc.fetch import browsers_stealth, router
    from wsc.fetch.browsers_fast import fetch_cf, fetch_pinchtab
    from wsc.fetch.http import fetch_wreq
    from wsc.fetch.shadow_api import discover_shadow_apis

    # P0-2 regression guard: verify Scrapling adapters wire `page_setup=` (NEVER `page_action=`)
    for fn in (browsers_stealth.fetch_scrapling, browsers_stealth.fetch_batch_stealth, discover_shadow_apis):
        src = inspect.getsource(fn)
        assert ("page_setup=" in src or '"page_setup"' in src) and "page_action=" not in src and '"page_action"' not in src

    # Fail-closed proxy/header rejection on engines that cannot honor them
    assert "rejected" in fetch_wreq("https://example.org", timeout=5.0, headers=None, proxy="http://127.0.0.1:8080").error.lower()
    assert "rejected" in fetch_cf("https://example.org", proxy="http://127.0.0.1:8080").error.lower()
    assert "rejected" in fetch_pinchtab("https://example.org", proxy="http://127.0.0.1:8080").error.lower()

    # Auto 403 / WAF shell escalation
    monkeypatch.setattr(router, "validate_public_url", lambda u, **kw: (u, ["93.184.216.34"]))
    monkeypatch.setattr(
        router,
        "fetch_http",
        lambda u, **kw: router.Page(url=u, status=200, engine="http", html="<title>Just a moment...</title>", markdown="Just a moment... Enable JavaScript and cookies to continue."),
    )
    monkeypatch.setattr(
        router,
        "fetch_obscura",
        lambda u, **kw: router.Page(url=u, status=200, engine="obscura", markdown="Real clean article body." * 20),
    )
    res = router.fetch("https://protected.example.org/post", engine="auto", archive=False)
    assert res.ok() and res.engine == "obscura" and "Real clean article" in res.markdown


def test_extractors_and_shadow_api_har_persistence(tmp_path: Path):
    from wsc.fetch.distill import extract_crawl4ai_schema, extract_css
    from wsc.fetch.shadow_api import compile_har_routes, lookup_shadow_routes

    html = "<html><body><h1>Hello OSS</h1><div class='card'><span class='t'>Item A</span></div></body></html>"
    assert extract_css(html, selectors={"heading": "h1"}, url="https://example.org/")["heading"] == ["Hello OSS"]
    recs = extract_crawl4ai_schema(html, {"name": "cards", "baseSelector": ".card", "fields": [{"name": "t", "selector": ".t", "type": "text"}]})
    assert recs and recs[0]["t"] == "Item A"

    har = tmp_path / "cap.har"
    har.write_text(json.dumps({"log": {"entries": [
        {"request": {"method": "GET", "url": "https://api.example.org/v1/items/123456"}, "response": {"status": 200, "content": {"mimeType": "application/json"}}},
        {"request": {"method": "GET", "url": "https://api.example.org/v1/items/789012"}, "response": {"status": 200, "content": {"mimeType": "application/json"}}},
    ]}}), encoding="utf-8")
    db = tmp_path / "shadow.db"
    routes = compile_har_routes(har, save=True, db_path=db)
    assert len(routes) == 1 and routes[0]["path_template"] == "/v1/items/{id}"
    cached = lookup_shadow_routes("https://api.example.org/anything", db_path=db)
    assert len(cached) == 1 and cached[0]["path_template"] == "/v1/items/{id}"
