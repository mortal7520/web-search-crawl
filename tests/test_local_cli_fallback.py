"""Offline unit tests for local CLI & manifest-driven read-only OpenCLI fallbacks."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
AR_ROOT = ROOT / "search" / "agent-reach"
for p in (str(ROOT), str(AR_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from agent_reach.integrations import mcp_server  # noqa: E402
from agent_reach.reading import local_cli_fallback as lcf, platforms, search_registry  # noqa: E402


def _isolate(monkeypatch, tmp_path: Path, *, enabled: bool = True, allow_browser: bool = True) -> None:
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("WSC_ENV_FILE", str(env_file))
    for spec in platforms._PAID_ENGINE_SPECS.values():
        monkeypatch.delenv(spec["env"], raising=False)
    monkeypatch.setattr(platforms, "_ENV_CACHE", None)
    monkeypatch.setattr(platforms, "STATE", platforms.State(tmp_path / "state"))
    monkeypatch.setenv("WSC_LOCAL_CLI_FALLBACK", "1" if enabled else "0")
    monkeypatch.setenv("WSC_LOCAL_CLI_ALLOW_BROWSER", "1" if allow_browser else "0")


def test_pytest_hermetic_default_and_disable_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("WSC_LOCAL_CLI_FALLBACK", raising=False)
    # Inside pytest, PYTEST_CURRENT_TEST disables local CLI fallback unless opted in.
    assert lcf.is_enabled() is False

    monkeypatch.setenv("WSC_LOCAL_CLI_FALLBACK", "0")
    assert lcf.is_enabled() is False

    monkeypatch.setenv("WSC_LOCAL_CLI_FALLBACK", "1")
    assert lcf.is_enabled() is True


def test_twitter_cli_fast_path_and_mcp_identity(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path, enabled=True)
    monkeypatch.setattr(
        platforms,
        "web_search",
        lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa cooldown")),
    )
    monkeypatch.setattr(
        platforms,
        "_open_websearch",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("X fast-path must run before slow web race")),
    )
    seen_cmds: list[list[str]] = []

    def fake_run_cmd(cmd):
        seen_cmds.append(list(cmd))
        payload = {
            "ok": True,
            "schema_version": "1",
            "data": [
                {
                    "id": "2011957172821737574",
                    "text": "Good prose cuts throat-clearing and concrete verbs beat adverbs.",
                    "author": {"screenName": "editor_test"},
                    "metrics": {"likes": 420, "retweets": 55, "views": 9800, "bookmarks": 110},
                    "createdAtISO": "2026-02-01T10:00:00+00:00",
                    "lang": "en",
                    "articleTitle": "Line Editing Craft",
                }
            ],
        }
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(platforms, "run_command", fake_run_cmd)
    res_x = platforms.search("x", "anti ai writing craft", after="2026-01-01", language="en", limit=3)
    assert res_x["state"] == "read_ok"
    assert res_x["source"]["engine"] == "twitter-cli (local-cli fallback)"
    assert res_x["source"]["primary_engine_failure"]["state"] == "cooldown"
    assert res_x["identity"] == "authenticated_local_cli"
    assert res_x["data"][0]["url"] == "https://x.com/editor_test/status/2011957172821737574"
    assert "--since" in seen_cmds[0] and "--lang" in seen_cmds[0]

    # platform="twitter" uses site="twitter.com", which must accept canonical x.com URLs via extra_domains
    res_tw = platforms.search("twitter", "anti ai writing craft", limit=3)
    assert res_tw["state"] == "read_ok" and res_tw["data"][0]["url"].startswith("https://x.com/")

    # MCP server preserves authenticated_local_cli identity honestly while anonymous routes keep anonymous
    class _FakeServer:
        def __init__(self, name):
            self.name = name

        def list_tools(self):
            return lambda fn: fn

        def call_tool(self):
            def register(fn):
                self.call_tool_handler = fn
                return fn
            return register

    monkeypatch.setattr(mcp_server, "HAS_MCP", True)
    monkeypatch.setattr(mcp_server, "Server", _FakeServer, raising=False)
    monkeypatch.setattr(mcp_server, "Tool", lambda **kw: SimpleNamespace(**kw), raising=False)
    monkeypatch.setattr(mcp_server, "TextContent", lambda **kw: SimpleNamespace(**kw), raising=False)
    srv = mcp_server.create_server()
    out = asyncio.run(srv.call_tool_handler("search", {"platform": "x", "query": "writing craft", "limit": 2, "cache_ttl": 0}))
    mcp_payload = json.loads(out[0].text)
    assert mcp_payload["identity"] == "authenticated_local_cli"
    assert mcp_payload["untrusted"] is True

    monkeypatch.setattr(
        platforms,
        "json_read",
        lambda url: {"url": url, "data": {"items": [{"full_name": "a/b", "html_url": "https://github.com/a/b", "description": "d"}]}},
    )
    out_anon = asyncio.run(srv.call_tool_handler("search", {"platform": "github", "query": "mcp", "limit": 1, "cache_ttl": 0}))
    assert json.loads(out_anon[0].text)["identity"] == "anonymous"


def test_xhs_cli_strips_xsec_token_and_passes_url_guard(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path, enabled=True)
    monkeypatch.setattr(platforms, "web_search", lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa off")))
    monkeypatch.setattr(platforms, "_open_websearch", lambda *a, **kw: ([], {"provider": "open-websearch"}))
    monkeypatch.setattr(search_registry, "fetch_protocol", lambda pid, q, **kw: ([], {"provider": pid}))

    xhs_payload = {
        "ok": True,
        "data": {
            "items": [
                {
                    "id": "67872493000000001802fbe0",
                    "xsec_token": "SECRET_XSEC_TOKEN_MUST_BE_STRIPPED",
                    "note_card": {
                        "display_title": "网文大神拆解细节描写",
                        "user": {"nickname": "测试作者"},
                        "interact_info": {"liked_count": "1200", "collected_count": "900", "comment_count": "30"},
                        "corner_tag_info": [{"type": "publish_time", "text": "2026-01-15"}],
                    },
                }
            ]
        },
    }
    monkeypatch.setattr(platforms, "run_command", lambda cmd: (0, json.dumps(xhs_payload, ensure_ascii=False), ""))
    res = platforms.search("xiaohongshu", "细节描写", limit=3)
    assert res["state"] == "read_ok"
    assert res["source"]["engine"] == "xhs-cli (local-cli fallback)"
    assert res["identity"] == "authenticated_local_cli"
    assert res["data"][0]["url"] == "https://www.xiaohongshu.com/explore/67872493000000001802fbe0"
    assert "xsec_token" not in res["data"][0]["url"]


def test_bili_cli_fallback_on_http_412(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path, enabled=True)
    monkeypatch.setattr(
        platforms,
        "json_read",
        lambda url: (_ for _ in ()).throw(platforms.Failure("blocked", "Bilibili HTTP 412")),
    )
    bili_payload = {
        "ok": True,
        "data": [
            {"id": "BV1rpWjevEip", "bvid": "BV1rpWjevEip", "title": "Python 实战", "author": "测试UP", "play": 1234, "duration": "12:30"}
        ],
    }
    monkeypatch.setattr(platforms, "run_command", lambda cmd: (0, json.dumps(bili_payload, ensure_ascii=False), ""))
    res = platforms.search("bilibili", "Python", limit=3)
    assert res["state"] == "read_ok"
    assert res["source"]["engine"] == "bili-cli (local-cli fallback)"
    assert res["source"]["primary_engine_failure"]["state"] == "blocked"
    assert res["data"][0]["bvid"] == "BV1rpWjevEip"
    assert res["data"][0]["url"] == "https://www.bilibili.com/video/BV1rpWjevEip"


def test_opencli_manifest_sites_and_linkedin_block(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path, enabled=True)
    # LinkedIn MUST remain hard-blocked even when fallback is active
    assert lcf.resolve_opencli_site("linkedin") is None
    assert lcf.resolve_opencli_site("linkedin-learning") is None
    assert lcf.resolve_opencli_site("web", site="www.linkedin.com") is None
    manifest = lcf._load_opencli_search_manifest()
    assert "linkedin" not in manifest and "linkedin-learning" not in manifest
    assert all(entry.get("access") == "read" for entry in manifest.values())

    monkeypatch.setattr(platforms, "web_search", lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa off")))
    monkeypatch.setattr(platforms, "_open_websearch", lambda *a, **kw: ([], {"provider": "open-websearch"}))
    monkeypatch.setattr(search_registry, "fetch_protocol", lambda pid, q, **kw: ([], {"provider": pid}))

    seen: list[list[str]] = []

    def fake_opencli(cmd):
        seen.append(list(cmd))
        if "linkedin" in cmd:
            raise AssertionError("OpenCLI must NEVER be invoked for LinkedIn")
        if "zhihu" in cmd:
            return 0, json.dumps({"ok": True, "data": [{"title": "知乎实录", "author": "编辑", "votes": 99, "url": "https://zhuanlan.zhihu.com/p/1"}]}), ""
        if "douyin" in cmd:
            return 0, json.dumps({"ok": True, "data": [{"desc": "抖音创作基本功", "author": "作家", "likes": 88, "url": "https://www.douyin.com/video/123"}]}), ""
        if "weixin" in cmd:
            return 0, json.dumps({"ok": True, "data": [{"title": "微信搜狗长文", "summary": "ok", "url": "https://weixin.sogou.com/link?url=abc"}]}), ""
        if "tiktok" in cmd:
            return 0, json.dumps({"ok": True, "data": [{"title": "TikTok writing tip", "author": "writer", "url": "https://www.tiktok.com/@w/video/99"}]}), ""
        if "hackernews" in cmd:
            return 0, json.dumps({"ok": True, "data": [{"rank": 1, "id": "1", "title": "HN Hit", "url": "https://news.ycombinator.com/item?id=1"}]}), ""
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(platforms, "run_command", fake_opencli)

    r_ln = platforms.search("linkedin", "python", limit=2)
    assert r_ln["returned"] == 0 and r_ln["source"]["engine"] == "fallback_chain_empty"

    r_zh = platforms.search("zhihu", "基本功", limit=2)
    assert r_zh["source"]["engine"] == "opencli:zhihu (local-cli fallback)" and r_zh["identity"] == "authenticated_local_cli"

    r_dy = platforms.search("douyin", "写作", limit=2)
    assert r_dy["source"]["engine"] == "opencli:douyin (local-cli fallback)" and "抖音创作基本功" in r_dy["data"][0]["title"]

    r_wx = platforms.search("wechat", "反AI写作", limit=2)
    assert r_wx["source"]["engine"] == "opencli:weixin (local-cli fallback)" and "weixin.sogou.com" in r_wx["data"][0]["url"]

    r_tt = platforms.search("web", "writing", site="tiktok.com", limit=2)
    assert r_tt["source"]["engine"] == "opencli:tiktok (local-cli fallback)"

    # Browser=False OpenCLI works even when WSC_LOCAL_CLI_ALLOW_BROWSER=0, while zhihu (browser=True) is skipped
    monkeypatch.setenv("WSC_LOCAL_CLI_ALLOW_BROWSER", "0")
    r_zh_no_br = platforms.search("zhihu", "基本功", limit=2)
    assert r_zh_no_br["returned"] == 0
    assert r_zh_no_br["source"]["engine_failures"]["opencli:zhihu"]["state"] == "unavailable"

    monkeypatch.setattr(
        search_registry,
        "fetch_protocol",
        lambda pid, q, **kw: (_ for _ in ()).throw(platforms.Failure("network_error", "hn api down")),
    )
    r_hn = platforms.search("hackernews", "MCP", limit=2)
    assert r_hn["state"] == "read_ok" and r_hn["source"]["engine"] == "opencli:hackernews (local-cli fallback)"


def test_cache_ttl_isolates_local_cli_enabled_vs_disabled(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path, enabled=False)
    monkeypatch.setattr(platforms, "web_search", lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa off")))
    monkeypatch.setattr(platforms, "_open_websearch", lambda *a, **kw: ([], {"provider": "open-websearch"}))
    monkeypatch.setattr(search_registry, "fetch_protocol", lambda pid, q, **kw: ([], {"provider": pid}))

    # Disabled first -> empty
    r_off = platforms.search("x", "isolation query", limit=2, cache_ttl=120)
    assert r_off["returned"] == 0

    # Enable fallback -> cache key includes local_cli flag, so it does not serve disabled empty result
    monkeypatch.setenv("WSC_LOCAL_CLI_FALLBACK", "1")
    monkeypatch.setattr(
        platforms,
        "run_command",
        lambda cmd: (0, json.dumps({"ok": True, "data": [{"id": "99", "text": "fresh hit", "author": {"screenName": "u"}}]}), ""),
    )
    r_on = platforms.search("x", "isolation query", limit=2, cache_ttl=120)
    assert r_on["returned"] == 1 and r_on["cache_hit"] is False
    r_on_cached = platforms.search("x", "isolation query", limit=2, cache_ttl=120)
    assert r_on_cached["returned"] == 1 and r_on_cached["cache_hit"] is True


def test_opencli_row_synthesizes_canonical_urls_and_search_all_uses_headless(monkeypatch, tmp_path):
    hn_row = lcf._opencli_normalize_row("hackernews", {"id": "44226145", "title": "Tell HN: Section 174"})
    assert hn_row is not None and hn_row["url"] == "https://news.ycombinator.com/item?id=44226145"
    so_row = lcf._opencli_normalize_row("stackoverflow", {"id": "999", "title": "SO Question"})
    assert so_row is not None and so_row["url"] == "https://stackoverflow.com/questions/999"
    pm_row = lcf._opencli_normalize_row("pubmed", {"pmid": "12345678", "title": "Bio Paper"})
    assert pm_row is not None and pm_row["url"] == "https://pubmed.ncbi.nlm.nih.gov/12345678/"
    ax_row = lcf._opencli_normalize_row("arxiv", {"id": "2501.00001", "title": "Preprint"})
    assert ax_row is not None and ax_row["url"] == "https://arxiv.org/abs/2501.00001"
    wd_row = lcf._opencli_normalize_row("wikidata", {"label": "Python", "qid": "Q28865"})
    assert wd_row is not None and wd_row["url"] == "https://www.wikidata.org/wiki/Q28865"
    yt_row = lcf._opencli_normalize_row("youtube", {"title": "Talk", "video_id": "dQw4w9WgXcQ"})
    assert yt_row is not None and yt_row["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    # search_all must set _headless_local_cli=True so browser-backed OpenCLI is never spawned in federated pool
    _isolate(monkeypatch, tmp_path, enabled=True, allow_browser=True)
    monkeypatch.setattr(platforms, "web_search", lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa off")))
    monkeypatch.setattr(platforms, "_open_websearch", lambda *a, **kw: ([], {"provider": "open-websearch"}))
    monkeypatch.setattr(
        search_registry,
        "fetch_protocol",
        lambda pid, q, **kw: (_ for _ in ()).throw(platforms.Failure("network_error", f"{pid} off")),
    )
    called_cmds: list[list[str]] = []

    def fake_run(cmd):
        called_cmds.append(list(cmd))
        if "hackernews" in cmd:
            return 0, json.dumps({"ok": True, "data": [{"id": "44226145", "title": "Tell HN"}]}), ""
        raise AssertionError(f"browser-backed site should have been skipped under search_all: {cmd}")

    monkeypatch.setattr(platforms, "run_command", fake_run)
    fed = platforms.search_all("mcp", platforms=["hackernews", "zhihu"], limit=2)
    assert fed["state"] == "read_ok"
    assert fed["returned"] == 1 and fed["data"][0]["platforms"] == ["hackernews"]
    assert fed["data"][0]["url"] == "https://news.ycombinator.com/item?id=44226145"
    assert any("hackernews" in c for c in called_cmds)
    assert not any("zhihu" in c for c in called_cmds)
