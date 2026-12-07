"""Regression tests verifying every confirmed finding from the CollabHub cross-family audit."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest import mock

import pytest

from wsc import __version__
from wsc.kernel.config import SRC_ROOT, find_bin, sqlite_journal_mode


def test_version_consistency_across_all_surfaces() -> None:
    """Assert version stays synchronized across wsc/__init__.py, pyproject.toml, modules.toml, Go CLI, and MCP."""
    pyproj = tomllib.loads((SRC_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    mods = tomllib.loads((SRC_ROOT / "modules.toml").read_text(encoding="utf-8"))
    go_src = (SRC_ROOT / "daemon" / "cli-go" / "main.go").read_text(encoding="utf-8")
    mcp_search = (SRC_ROOT / "wsc" / "surfaces" / "mcp_search.py").read_text(encoding="utf-8")

    assert pyproj["project"]["version"] == __version__
    assert mods["modules"]["kernel_core"]["version"] == __version__
    m_go = re.search(r'"version"\s*:\s*"([^"]+)"', go_src)
    assert m_go and m_go.group(1) == __version__
    major_minor = ".".join(__version__.split(".")[:2])
    assert mods["schema_version"] == major_minor
    assert f'"schema_version": "{major_minor}"' in mcp_search


def test_mcp_proxy_blocks_disallowed_tools_call_and_unknown_profile() -> None:
    """mcp_proxy.mjs must reject unknown --profile with exit 2 and enforce profile allowlist on tools/call."""
    node = find_bin("node.exe", "node") if os.name == "nt" else find_bin("node")
    if not node:
        pytest.skip("node not installed")
    proxy = SRC_ROOT / "wsc" / "surfaces" / "mcp_proxy.mjs"

    # 1) Unknown profile fails closed with exit 2
    bad = subprocess.run(
        [node, str(proxy), "--profile", "nonexistent", "--", node, "-e", ""],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert bad.returncode == 2
    assert "Unknown --profile" in bad.stderr

    # 2) core profile blocks tools/call for crawl_watch with JSON-RPC -32601 without spawning child
    req = json.dumps({
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools/call",
        "params": {"name": "crawl_watch", "arguments": {"action": "list"}},
    }) + "\n"
    proc = subprocess.run(
        [node, str(proxy), "--profile", "core", "--", node, "-e", "process.exit(42)"],
        input=req,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0
    reply = json.loads(proc.stdout.strip().splitlines()[0])
    assert reply["id"] == 99
    assert reply["error"]["code"] == -32601
    assert "crawl_watch" in reply["error"]["message"]


def test_mcp_local_path_confinement_blocks_secrets_and_outside_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP crawl_doc / crawl_vision_locate must block secret directories and paths outside allowed roots."""
    from wsc.surfaces.mcp_crawl import _check_mcp_local_path, crawl_doc

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    ok_file = allowed / "note.md"
    ok_file.write_text("# ok", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    bad_file = outside / "secret.txt"
    bad_file.write_text("nope", encoding="utf-8")

    env_file = allowed / ".env"
    env_file.write_text("API_KEY=secret", encoding="utf-8")

    monkeypatch.setenv("WSC_DOC_ROOTS", str(allowed))
    p, err = _check_mcp_local_path(str(ok_file))
    assert p == ok_file.resolve() and err == ""

    p2, err2 = _check_mcp_local_path(str(bad_file))
    assert p2 is None and "blocked_path" in err2

    p3, err3 = _check_mcp_local_path(str(env_file))
    assert p3 is None and "blocked_path" in err3

    doc_res = json.loads(crawl_doc(str(bad_file)))
    assert doc_res["ok"] is False
    assert "blocked_path" in doc_res["error"]


def test_alternate_markdown_strips_headers_against_alt_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross-origin alternate-markdown Link is rejected by distiller, and post-redirect alternate strips Cookie/Authorization."""
    from wsc.fetch import http as http_mod
    from wsc.fetch.distill import find_alternate_markdown_url
    from wsc.kernel.models import Page

    assert find_alternate_markdown_url('<https://evil.example/leak.md>; rel="alternate"; type="text/markdown"', "https://docs.example.org/page") == ""

    seen_headers: list[dict[str, str] | None] = []
    real_fetch_http = http_mod.fetch_http

    def _spy_fetch_http(url: str, **kw):
        if kw.get("follow_alt_md") is False:
            seen_headers.append(kw.get("headers"))
            return Page(url=url, status=200, engine="http:mock", markdown="# clean", meta={"edge_markdown": True})
        return real_fetch_http(url, **kw)

    monkeypatch.setattr(http_mod, "fetch_http", _spy_fetch_http)
    monkeypatch.setattr(
        http_mod,
        "cached_http_get",
        lambda url, headers, send_raw, **kw: (
            200,
            {
                "content-type": "text/html",
                "link": '</page.md>; rel="alternate"; type="text/markdown"',
                "x-wsc-final-url": "https://cdn.example.org/page",
            },
            b"<html><body>hi</body></html>",
            {"cache_hit": True},
        ),
    )
    res = real_fetch_http(
        "https://docs.example.org/page",
        headers={"Authorization": "Bearer secret", "Cookie": "sid=1", "X-Custom": "keep"},
        use_cache=True,
    )
    assert res.ok()
    assert len(seen_headers) == 1
    assert seen_headers[0] is not None
    assert "Authorization" not in seen_headers[0]
    assert "Cookie" not in seen_headers[0]
    assert seen_headers[0].get("X-Custom") == "keep"


def test_robots_unreachable_disallows_per_rfc9309() -> None:
    """RFC 9309 §2.3.1.4: unreachable/5xx robots.txt (None) must disallow; 404 ('') must allow."""
    from wsc.kernel import cache as cache_mod

    cache_mod._ROBOTS_CACHE.clear()
    r_5xx = cache_mod.check_robots_txt("https://unreachable.example/page", fetch_text=lambda _u: None)
    assert r_5xx["allowed"] is False

    r_404 = cache_mod.check_robots_txt("https://no-robots.example/page", fetch_text=lambda _u: "")
    assert r_404["allowed"] is True


def test_fusion_preserves_case_sensitive_url_paths_and_queries() -> None:
    """RRF URL canonicalization must lowercase scheme+host only, preserving case-sensitive IDs like ?v=AbC vs ?v=abc."""
    from wsc.search.fusion import fuse_and_deduplicate

    rows = [
        {"url": "HTTPS://YouTube.COM/watch?v=AbC123", "title": "Video One", "snippet": "First unique clip", "source": "s1"},
        {"url": "https://youtube.com/watch?v=abc123", "title": "Video Two", "snippet": "Second distinct clip", "source": "s1"},
        {"url": "https://youtube.com/watch?v=AbC123", "title": "Video One", "snippet": "Duplicate same-case", "source": "s2"},
    ]
    out = fuse_and_deduplicate(rows)
    urls = [r["url"] for r in out]
    assert len(out) == 2
    assert any("v=AbC123" in u for u in urls)
    assert any("v=abc123" in u for u in urls)


def test_registry_order_independent_missing_dep_and_corrupt_toml(tmp_path: Path) -> None:
    """Transitive has_missing_dep must not depend on TOML declaration order, and corrupt TOML must not raise."""
    from wsc.kernel.registry import last_spec_error, load_modules, load_spec_raw

    spec = tmp_path / "modules.toml"
    spec.write_text(
        """
[modules.a]
enabled = true
depends_on = ["b", "e"]

[modules.b]
enabled = false

[modules.c]
enabled = true
required_paths = ["missing_file.py"]

[modules.e]
enabled = true
depends_on = ["c"]
""",
        encoding="utf-8",
    )
    mods = load_modules(modules_toml=spec, overlay_toml=tmp_path / "ov.toml", repo_root=tmp_path)
    assert mods["a"]["state"] == "DEGRADED"
    assert mods["a"]["has_missing_dep"] is True

    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("[modules.broken\n", encoding="utf-8")
    assert load_spec_raw(bad_toml) == {}
    assert "TOMLDecodeError" in last_spec_error()


def test_crawl4ai_and_websocket_ssrf_fail_closed() -> None:
    """Missing Crawl4AI hook fails closed, and ws:// loopback subresources are blocked."""
    from wsc.fetch.browsers_crawl import _attach_ssrf_hook
    from wsc.kernel.net_guard import NetGuardError, is_safe_subresource_url

    class _Dummy:
        crawler_strategy = object()

    with pytest.raises(NetGuardError):
        _attach_ssrf_hook(_Dummy(), private=False)

    assert is_safe_subresource_url("ws://127.0.0.1:9222/devtools") is False
    assert is_safe_subresource_url("wss://169.254.169.254/latest") is False


def test_gpu_sidecar_eviction_skips_in_flight_and_blocks_remote_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """VRAM eviction must skip sidecars with _in_flight > 0, and non-loopback GPU env URLs fail closed."""
    from wsc.gpu import sidecar as sc_mod

    stopped: list[str] = []

    class _FakeSidecar:
        def __init__(self, name: str, in_flight: int):
            self.name = name
            self._in_flight = in_flight

        def stop(self):
            stopped.append(self.name)

    monkeypatch.setattr(sc_mod, "free_vram_mib", lambda: 512)
    monkeypatch.setattr(sc_mod, "_POOL", {"embed": _FakeSidecar("embed", 1), "rerank": _FakeSidecar("rerank", 0)})
    sc_mod._evict_if_vram_tight("vision")
    assert "embed" not in stopped
    assert "rerank" in stopped

    monkeypatch.setenv("WSC_LLAMA_EMBED_URL", "http://198.51.100.10:8080")
    monkeypatch.delenv("WSC_ALLOW_REMOTE_GPU", raising=False)
    with pytest.raises(ValueError, match="loopback"):
        sc_mod.get_sidecar("embed")


def test_providers_cli_query_flag_injection_guard() -> None:
    from wsc.search.providers import _safe_cli_query

    assert not _safe_cli_query("--owner=evil").startswith("-")
    assert _safe_cli_query("LanceDB hybrid") == "LanceDB hybrid"


def test_cli_exit_codes_reflect_failure(tmp_path: Path) -> None:
    """CLI warc/graph subcommands must return non-zero exit code when ok is False."""
    from wsc.surfaces.cli import main

    rc_warc = main(["warc", str(tmp_path / "does_not_exist.warc.gz")])
    assert rc_warc == 1

    rc_graph = main(["graph", "add", "--subject", "", "--predicate", "", "--object", ""])
    assert rc_graph == 1


def test_wsl_drvfs_journal_mode() -> None:
    with mock.patch("wsc.kernel.config.os.name", "posix"):
        assert sqlite_journal_mode("/mnt/d/Apps/WebSearchCrawl/state/cache.db") == "DELETE"
        assert sqlite_journal_mode("/home/mortal/.local/share/wsc/cache.db") == "WAL"


def test_cua_driver_073_elements_wh_frame_and_pid_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """CuaDriver 0.73.1 returns `frame: {x, y, w, h}` + `element_token`, and MCP default `pid=0` must not shadow `app=`."""
    from wsc.desktop import cua_vision

    calls: list[tuple[str, dict]] = []

    def _fake_cua_call(tool: str, args=None, **kw):
        calls.append((tool, dict(args or {})))
        if tool == "list_windows":
            return {
                "windows": [
                    {"pid": 100, "window_id": 11, "z_index": 1, "minimized": False},
                    {"pid": 200, "window_id": 22, "z_index": 5, "minimized": False},
                ]
            }
        return {
            "snapshot_id": "s0001",
            "elements": [
                {"label": "关闭", "role": "Button", "element_token": "s0001:2", "frame": {"x": 1874, "y": 0, "w": 46, "h": 40}},
            ],
        }

    monkeypatch.setattr(cua_vision, "is_module_enabled", lambda _m: True)
    monkeypatch.setattr(cua_vision, "cua_call", _fake_cua_call)
    res = cua_vision.resolve_click_target(
        uia_match=None,
        screenshot_path=None,
        target_description="关闭",
        width=1920,
        height=1080,
        app="chrome",
        pid=0,
    )
    assert res["found"] is True
    assert res["source"] == "cua_driver_uia"
    assert res["x"] == 1897 and res["y"] == 20
    assert res["element_token"] == "s0001:2"
    assert res["pid"] == 200 and res["window_id"] == 22
    assert calls[0][0] == "list_windows" and calls[0][1]["app"] == "chrome"
    assert calls[1][0] == "get_window_state" and calls[1][1]["tree_format"] == "elements"


def test_twitter_cli_data_envelope_normalization() -> None:
    """twitter_wrapper.py returns `{"ok": true, "data": [...]}` with `author.screenName` + `id` + `text`."""
    from wsc.search.providers import _normalize_twitter_item, _unwrap_items

    raw = {
        "ok": True,
        "data": [
            {
                "id": "2100528424536461572",
                "text": "LanceDB hybrid search is super fast!\nSecond line.",
                "author": {"screenName": "xuanwo", "name": "Xuanwo"},
            }
        ],
    }
    items = _unwrap_items(raw)
    assert len(items) == 1
    norm = _normalize_twitter_item(items[0])
    assert norm["url"] == "https://x.com/xuanwo/status/2100528424536461572"
    assert norm["title"].startswith("@xuanwo: LanceDB")
    assert "hybrid search" in norm["snippet"]

