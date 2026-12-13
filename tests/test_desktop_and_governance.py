"""L4b/L4c/L5 tests: CuaDriver read-only screenshot safety, official Rust tach + SPDX firewall, CLI compat (`wsc read`, `crawl --format markdown`, WinError 123 safety), and MCP proxy idle-reap initialize replay."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_official_rust_tach_spdx_firewall_and_full_audit():
    from wsc.governance.audit import is_license_compliant, run_full_audit

    rep = run_full_audit(write_receipt=False, repo=ROOT)
    tach_res = rep["tach"]
    assert tach_res["ok"] is True, f"tach check/check-external failed: {tach_res}"

    assert is_license_compliant("MIT") is True
    assert is_license_compliant("Apache-2.0") is True
    assert is_license_compliant("MIT OR GPL-3.0-only") is True
    for bad in ("GPL", "AGPL-3.0", "EUPL-1.2", "OSL-3.0", "EPL-2.0", "CC-BY-NC-4.0", "OSI Approved | GPLv3"):
        assert is_license_compliant(bad) is False, f"Should have blocked {bad}"

    lic = rep["licenses"]
    assert lic["ok"] is True, f"Blocked licenses found: {lic['blocked']}"

    assert rep["ok"] is True and not rep["missing_contracts"] and not rep["resurrected_tombstones"]


def test_cua_vision_never_overwrites_input_screenshot(monkeypatch, tmp_path: Path):
    from wsc.desktop import cua_vision

    img = tmp_path / "caller_input.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nORIGINAL")
    seen_out: list[object] = []

    def _fake_query(desc, **kw):
        seen_out.append(kw.get("screenshot_out"))
        return {"found": True, "x": 140, "y": 220, "matched_label": "save"}

    monkeypatch.delenv("CUA_DRIVER_DISABLED", raising=False)
    monkeypatch.setattr(cua_vision, "is_module_enabled", lambda m: True)
    monkeypatch.setattr(cua_vision, "query_cua_uia", _fake_query)
    res = cua_vision.resolve_click_target(uia_match=None, screenshot_path=img, target_description="Save", width=1920, height=1080, app="Notepad")
    assert res["source"] == "cua_driver_uia" and seen_out == [None] and img.read_bytes() == b"\x89PNG\r\n\x1a\nORIGINAL"


def test_cli_sibling_compat_and_win_safe_inline_memory_text(monkeypatch, capsys):
    from wsc.kernel.models import Page
    from wsc.surfaces import cli

    monkeypatch.setattr("wsc.fetch.router.fetch", lambda u, **kw: Page(url=u, status=200, engine="http", markdown="# Compat OK"))
    # WriteHub calls `wsc read <url>` and `crawl fetch <url> --format markdown`
    assert cli.main(["read", "https://example.org"]) == 0
    assert "# Compat OK" in capsys.readouterr().out
    assert cli.main(["fetch", "https://example.org", "--format", "markdown"]) == 0
    assert "# Compat OK" in capsys.readouterr().out

    # Windows WinError 123 safety on inline strings containing `:`, `?`, `<`, `>`
    from wsc.kernel.config import safe_is_file

    assert safe_is_file("title: test? <x> | invalid*path") is False


def test_watch_cli_and_mcp_keep_partial_failures(monkeypatch, capsys, tmp_path):
    from wsc.kernel import cache
    from wsc.kernel.models import Page
    from wsc.surfaces import cli, mcp_crawl

    urls = ["https://example.org/a", "https://example.org/b"]
    monkeypatch.setattr(cache, "STATE_DIR", tmp_path)
    monkeypatch.setattr(cache, "watch_list", lambda: [{"url": u} for u in urls])
    monkeypatch.setattr(cache, "watch_touch_304", lambda *args, **kwargs: None)
    responses = {urls[0]: Page(url=urls[0], status=304), urls[1]: Page(url=urls[1], status=503, error="offline")}
    monkeypatch.setattr("wsc.fetch.router.fetch", lambda url, **kwargs: responses[url])
    assert cli.main(["watch", "check"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report == json.loads(mcp_crawl.crawl_watch("check"))
    assert not report["ok"] and report["failed"] == report["succeeded"] == 1
    assert report["results"][0]["not_modified_304"]


def test_batch_cli_and_mcp_keep_engine_and_ingestion(monkeypatch, capsys):
    from wsc.store import pipeline
    from wsc.surfaces import cli, mcp_crawl

    url = "https://example.org/"

    def fake_crawl(urls, *, max_concurrency, **kwargs):
        return {"ok": True, "pages": urls, "engine": "crawl4ai", "limit": max_concurrency}

    def fake_scrape(urls, *, max_pages, **kwargs):
        return {"ok": True, "pages": urls, "engine": "scrapling", "limit": max_pages}

    monkeypatch.setattr(pipeline, "ingest_pages", lambda pages: {"ingested_pages": len(pages), "ingest_errors": [], "index_ok": True})
    monkeypatch.setattr(pipeline, "crawl_batch_pages", fake_crawl)
    monkeypatch.setattr("wsc.fetch.browsers_stealth.fetch_batch_stealth", fake_scrape)
    for engine in ("crawl4ai", "scrapling"):
        assert cli.main(["batch", url, "--engine", engine, "--concurrency", "3", "--ingest"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report == json.loads(mcp_crawl.crawl_batch([url], engine, max_concurrency=3, ingest_memory=True))
        assert report["engine"] == engine and report["limit"] == 3 and report["ingested_pages"] == 1


def test_mcp_servers_host_scripts_and_proxy_idle_reap_handshake_replay():
    from wsc.surfaces.mcp_crawl import mcp as wsc_mcp
    from wsc.surfaces.mcp_search import mcp as ar_mcp

    assert wsc_mcp.name == "web-search-crawl"
    assert ar_mcp.name == "agent-reach"

    # Real end-to-end stdio smoke test verifying fd=1 isolation on BOTH MCP v2 servers
    for mod_name, expected_tool in (("wsc.surfaces.mcp_crawl", "crawl_fetch"), ("wsc.surfaces.mcp_search", "list_platforms")):
        p = subprocess.Popen(
            [sys.executable, "-m", mod_name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert p.stdin and p.stdout
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}}}) + "\n")
            p.stdin.flush()
            init_resp = json.loads(p.stdout.readline())
            assert init_resp["id"] == 1 and "result" in init_resp
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n")
            p.stdin.flush()
            tools_resp = json.loads(p.stdout.readline())
            tnames = [t["name"] for t in tools_resp["result"]["tools"]]
            assert expected_tool in tnames
        finally:
            if p.stdin:
                p.stdin.close()
            p.wait(timeout=8)

    # Verify all 4 live host bridge scripts still import cleanly via backward-compat shims
    for name in ("github_mcp_wrapper.py", "remote_mcp_stdio.py", "opencli_wrapper.py", "twitter_wrapper.py"):
        p = ROOT / "scripts" / name
        spec = importlib.util.spec_from_file_location(p.stem, p)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

    # Verify P0-4 fix: mcp_proxy.mjs replays `initialize` + `notifications/initialized` on respawn after idle reap!
    if node := shutil.which("node"):
        strict_server_js = (
            "let inited = false, buf = '';\n"
            "process.stdin.setEncoding('utf8');\n"
            "process.stdin.on('data', ch => {\n"
            "  buf += ch;\n"
            "  let nl;\n"
            "  while ((nl = buf.indexOf('\\n')) !== -1) {\n"
            "    const m = JSON.parse(buf.slice(0, nl)); buf = buf.slice(nl + 1);\n"
            "    if (m.method === 'initialize') { inited = true; console.log(JSON.stringify({jsonrpc:'2.0',id:m.id,result:{protocolVersion:'2025-11-25'}})); }\n"
            "    else if (m.method === 'notifications/initialized') {}\n"
            "    else if (!inited) { console.log(JSON.stringify({jsonrpc:'2.0',id:m.id,error:{code:-32602,message:'not initialized'}})); }\n"
            "    else if (m.method === 'tools/list') { console.log(JSON.stringify({jsonrpc:'2.0',id:m.id,result:{tools:[{name:'crawl_fetch'},{name:'crawl_vision_locate'}]}})); }\n"
            "    else if (m.method === 'tools/call') { console.log(JSON.stringify({jsonrpc:'2.0',id:m.id,result:{ok:true,pid:process.pid}})); }\n"
            "  }\n"
            "});\n"
        )
        proc = subprocess.Popen(
            [node, str(ROOT / "wsc" / "surfaces" / "mcp_proxy.mjs"), "--profile", "core", "--idle-ms", "250", "--", node, "-e", strict_server_js],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdin and proc.stdout
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            proc.stdin.flush()
            r1 = json.loads(proc.stdout.readline())
            assert r1["id"] == 1 and "result" in r1

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n")
            proc.stdin.flush()
            r2 = json.loads(proc.stdout.readline())
            assert [t["name"] for t in r2["result"]["tools"]] == ["crawl_fetch"]

            # Wait for idle reap (>350ms), then send tools/call -> must respawn, replay handshake, and succeed (NOT -32602)!
            import time

            time.sleep(0.45)
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "crawl_fetch"}}) + "\n")
            proc.stdin.flush()
            r3 = json.loads(proc.stdout.readline())
            assert r3["id"] == 3 and r3.get("result", {}).get("ok") is True, f"Respawn failed: {r3}"
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
