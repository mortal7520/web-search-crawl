"""L2 Fetch, Distillation, Browser SSRF (`page_setup`), Proxy Enforcement, WAF Escalation, and Shadow API tests."""

from __future__ import annotations

import inspect
import json
from pathlib import Path


def test_http_declared_charsets_and_bom():
    from wsc.kernel.config import decode_http_bytes

    for encoding in ("gbk", "gb18030", "utf-8"):
        phrase = "一份自制样本" + ("\U00020000" if encoding == "gb18030" else "")
        text = f"<p>{phrase}</p>"
        for header, tag in (
            (f'text/html; CHARSET="{encoding}"', ""),
            ("text/html", f"<meta charset='{encoding}'>"),
            ("text/html", f"<META content='text/html; charset={encoding}' HTTP-EQUIV='Content-Type'>"),
        ):
            doc = tag + text
            assert decode_http_bytes(doc.encode(encoding), header) == doc

    doc = '<meta charset="GBK">正文'
    assert decode_http_bytes(doc.encode("utf-8-sig"), "text/html; charset=gbk") == doc
    assert decode_http_bytes(doc.encode("utf-16"), "text/html; charset=utf8") == doc
    for label in ("gb2312", "GBK", "x-gbk"):
        doc = f"<meta charset={label}><p>雨后\U00020000</p>"
        assert decode_http_bytes(doc.encode("gb18030"), "text/html") == doc
    for label in ("x-unknown", "replacement", "iso-2022-cn", "base64"):
        doc = f"<meta charset={label}><p>原文</p>"
        assert decode_http_bytes(doc.encode(), "text/html; charset=utf-8") == doc
    # Do not treat fragments in JSON, comments or script strings as declarations.
    for doc, kind in (
        ('{"html":"<meta charset=gbk>天气很好"}', "application/json"),
        ("<!-- <meta charset=gbk> -->天气很好", "text/html"),
        ("<script>'<meta charset=gbk>'</script>天气很好", "text/html"),
    ):
        assert decode_http_bytes(doc.encode(), kind) == doc


def test_conflicting_charset_and_binary_noise(monkeypatch):
    from wsc.fetch import http

    def get(ctype, raw):
        monkeypatch.setattr(http, "cached_http_get", lambda *args, **kwargs: (200, {"content-type": ctype}, raw, {"cache_hit": True}))
        return http.fetch_http('https://example.org/path')

    def html(label, text, charset):
        return f"<html><head><meta charset='{label}'></head><body><p>{text}</p></body></html>".encode(charset)

    text = "落雨的石桥和青瓦。"
    p = get("text/html; charset=UTF-8", html("gb18030", text + "\U00020000", "gb18030"))
    assert p.ok() and text in p.markdown
    p = get("text/html; charset=GBK", html("utf-8", text, "utf-8"))
    assert p.ok() and text in p.markdown
    p = get("text/html; charset=utf-8", b"<p>" + b"\xff"*18 + b"</p>")
    assert not p.ok() and p.error.startswith("low_quality")
    p = get("text/html", b"<html><head><!--\xff--></head><body><p>readable</p></body></html>")
    assert p.ok() and "readable" in p.markdown and p.meta["decode_issue"] == "invalid_bytes"
    for header, tag in (("text/html; charset=GBK", b""), ("text/html", b"<meta charset=GB18030>")):
        raw = b"<html><head>" + tag + b"<!--\xff--></head><body><p>" + text.encode("gbk") + b"</p></body></html>"
        p = get(header, raw)
        assert p.ok() and text in p.markdown and p.meta["decode_issue"] == "invalid_bytes"
        p = get(header, raw.replace(b"<!--\xff-->", b"").replace(b"</p>", b"\xff</p>"))
        assert not p.ok() and "invalid_bytes" in p.error and text in p.markdown
    # Both strict decoders accept these bytes with different output.
    p = get("text/html; charset=gbk", html("UTF-8", "天气很好", "utf-8"))
    assert not p.ok() and p.error.startswith("low_quality")
    p = get("text/html; charset=gbk", "<p>天气很好</p>".encode())
    assert not p.ok() and p.meta["decode_issue"] == "ambiguous_encoding"
    p = get("text/plain; charset=iso-8859-1", b"caf\xe9")
    assert p.ok() and p.markdown == "café"


def test_http_text_quality_and_mcp_spill(monkeypatch, tmp_path):
    """A transport success with unreadable text must stay a failure through MCP."""
    import pytest
    from wsc.fetch import http, router
    from wsc.kernel import config
    from wsc.surfaces.mcp_crawl import crawl_fetch

    url = "https://example.org/fiction"
    monkeypatch.setattr(config, "OUT_DIR", tmp_path)
    monkeypatch.setattr(router, "validate_public_url", lambda u, **kwargs: (u, []))
    monkeypatch.setattr(router, "check_robots_txt", lambda *args: {"allowed": True})
    monkeypatch.setattr(router, "get_preferred_engine", lambda u: "")
    monkeypatch.setattr(router, "fetch_obscura", lambda *args, **kwargs: pytest.fail("text quality must not escalate access"))
    for sample, code in [
        ("\ufffd" * 900, "low_quality"),
        (("测试行" + "\ue002\uf042") * 180, "incomplete"),
        (("测试行" + "\U000f0002\U00100001") * 180, "incomplete"),
    ]:
        raw = sample.encode("utf-8")
        monkeypatch.setattr(http, "cached_http_get", lambda *a, **k: (200, {"content-type": "text/plain"}, raw, {"cache_hit": True}))
        p = http.fetch_http(url)
        assert not p.ok() and p.status == 200 and p.error.startswith(code)
        assert p.markdown == sample
        monkeypatch.setattr(router, "fetch_http", lambda *args, **kwargs: p)
        result = json.loads(crawl_fetch(url, engine="auto", respect_robots=True, max_chars=550))
        assert result["spilled"] and not result["ok"] and result["error"].startswith(code)
        small = crawl_fetch(url, engine="http", max_chars=280)
        assert len(small) <= 280 and json.loads(small)["ok"] is False
        assert not p.body_sha
    clean = ("一条普通记录" * 40 + "\ue002").encode()
    monkeypatch.setattr(http, "cached_http_get", lambda *a, **k: (200, {"content-type": "text/plain"}, clean, {}))
    assert http.fetch_http(url).ok()


def test_http_gb18030_real_cache_and_title(monkeypatch, tmp_path):
    from wsc.fetch import http
    from wsc.kernel.cache import cached_http_get

    url = "https://example.org/fixture"
    phrase = "清晨的市集\U00020000"
    body = f'<html><head><meta charset=GB18030><title>{phrase}</title></head><body><p>{phrase * 30}</p></body></html>'
    hits = []

    def origin(headers):
        hits.append(1)
        return 200, {"content-type": "text/html", "cache-control": "public, max-age=600"}, body.encode("gb18030")

    def cache(u, headers, **kwargs):
        return cached_http_get(u, headers=headers, send_raw=origin, db_path=tmp_path / "enc.db")

    monkeypatch.setattr(http, "cached_http_get", cache)
    first, second = http.fetch_http(url), http.fetch_http(url)
    assert len(hits) == 1 and second.meta["cache_hit"]
    for p in (first, second):
        assert p.ok() and phrase in p.title and phrase in p.markdown and "\ufffd" not in p.markdown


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
