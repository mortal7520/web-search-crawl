"""Offline unit tests for Tier-0 APIs, parallel Tier-1 race fallback, and cache_ttl in agent_reach."""

from __future__ import annotations

import argparse
import http.client
import io
import json
import sys
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AR_ROOT = ROOT / "search" / "agent-reach"
for p in (str(ROOT), str(AR_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from agent_reach.integrations import mcp_server  # noqa: E402
from agent_reach.reading import cli as reading_cli, platforms, search_registry  # noqa: E402


def _isolate_paid_keys(monkeypatch, tmp_path: Path, extra_env: dict[str, str] | None = None) -> None:
    env_file = tmp_path / "empty.env"
    if extra_env:
        env_file.write_text("\n".join(f"{k}={v}" for k, v in extra_env.items()) + "\n", encoding="utf-8")
    else:
        env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("WSC_ENV_FILE", str(env_file))
    for spec in platforms._PAID_ENGINE_SPECS.values():
        monkeypatch.delenv(spec["env"], raising=False)
    monkeypatch.setattr(platforms, "_ENV_CACHE", None)


def test_web_search_falls_back_through_open_websearch_ddgs_bing_searxng(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path)

    def exa_down(*a, **kw):
        raise platforms.Failure("rate_limited", "Exa 429 rate limit")

    monkeypatch.setattr(platforms, "web_search", exa_down)
    monkeypatch.setattr(
        platforms,
        "_open_websearch",
        lambda q, site=None, limit=5: (
            [{"title": "OW Hit", "url": "https://example.org/ow", "snippet": "via open-websearch"}],
            {"provider": "open-websearch"},
        ),
    )
    monkeypatch.setattr(search_registry, "fetch_protocol", lambda pid, q, **kw: ([], {"provider": pid}))
    res1 = platforms.search("web", "小说基本功", limit=5)
    assert res1["state"] == "read_ok"
    assert res1["source"]["engine"] == "open-websearch (fallback)"
    assert res1["source"]["primary_engine_failure"]["state"] == "rate_limited"
    assert res1["data"][0]["url"] == "https://example.org/ow"

    def exa_cooldown(*a, **kw):
        raise platforms.Failure("cooldown", "Exa cooldown active")

    def ow_down(*a, **kw):
        raise platforms.Failure("unavailable", "open-websearch failed")

    def ddgs_ok(pid, q, **kw):
        if pid == "engines":
            return (
                [{"title": "DDGS Hit", "url": "https://example.org/ddgs", "snippet": "via ddgs"}],
                {"provider": "ddgs"},
            )
        if pid == "bing-cn":
            return ([], {"provider": "bing-cn"})
        raise AssertionError(f"unexpected protocol: {pid}")

    monkeypatch.setattr(platforms, "web_search", exa_cooldown)
    monkeypatch.setattr(platforms, "_open_websearch", ow_down)
    monkeypatch.setattr(search_registry, "fetch_protocol", ddgs_ok)
    res2 = platforms.search("web", "小说基本功", limit=5)
    assert res2["source"]["engine"] == "ddgs (fallback)"
    assert res2["source"]["primary_engine_failure"]["state"] == "cooldown"

    def fetch_bing_only(pid, q, **kw):
        if pid == "engines":
            return ([], {"provider": "ddgs"})
        if pid == "bing-cn":
            return (
                [{"title": "Bing Hit", "url": "https://example.org/bing", "snippet": "via bing"}],
                {"provider": "bing-cn"},
            )
        raise platforms.Failure("unavailable", f"{pid} off")

    monkeypatch.setattr(search_registry, "fetch_protocol", fetch_bing_only)
    res3 = platforms.search("web", "小说基本功", limit=5)
    assert res3["source"]["engine"] == "bing-cn (fallback)"

    def fetch_searxng_only(pid, q, **kw):
        if pid in ("engines", "bing-cn"):
            raise platforms.Failure("network_error", f"{pid} network down")
        if pid == "searxng":
            return (
                [{"title": "SearX Hit", "url": "https://example.org/searx", "snippet": "via searx"}],
                {"provider": "searxng"},
            )
        raise AssertionError(f"unexpected protocol: {pid}")

    monkeypatch.setattr(search_registry, "fetch_protocol", fetch_searxng_only)
    res4 = platforms.search("web", "小说基本功", limit=5)
    assert res4["source"]["engine"] == "searxng (fallback)"


def test_site_search_skips_domain_mismatched_fallback_results(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path)
    monkeypatch.setattr(
        platforms,
        "web_search",
        lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa cooldown")),
    )
    monkeypatch.setattr(
        platforms,
        "_open_websearch",
        lambda q, site=None, limit=5: (
            [{"title": "Baike", "url": "https://baike.baidu.com/item/x", "snippet": "wrong domain"}],
            {"provider": "open-websearch"},
        ),
    )

    def fake_fetch(pid, q, **kw):
        assert "site:zhihu.com" in q
        if pid == "engines":
            return (
                [{"title": "Zhihu Answer", "url": "https://zhuanlan.zhihu.com/p/12345", "snippet": "craft"}],
                {"provider": "ddgs"},
            )
        if pid == "bing-cn":
            return ([], {"provider": "bing-cn"})
        raise AssertionError(f"unexpected {pid}")

    monkeypatch.setattr(search_registry, "fetch_protocol", fake_fetch)
    res = platforms.search("zhihu", "小说基本功", limit=5)
    assert res["state"] == "read_ok"
    assert res["source"]["engine"] == "ddgs (fallback)"
    assert res["source"]["engine_failures"]["open-websearch"]["state"] == "empty"
    assert res["data"][0]["url"] == "https://zhuanlan.zhihu.com/p/12345"


def test_parallel_race_respects_grace_and_cuts_slow_open_websearch(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path)
    monkeypatch.setattr(
        platforms,
        "web_search",
        lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa cooldown")),
    )

    def slow_ow(*a, **kw):
        time.sleep(1.3)
        return ([{"title": "Late OW", "url": "https://example.org/late", "snippet": "late"}], {"provider": "open-websearch"})

    def fast_ddgs_only(pid, q, **kw):
        if pid == "engines":
            return ([{"title": "Fast DDGS", "url": "https://example.org/fast", "snippet": "fast"}], {"provider": "ddgs"})
        raise platforms.Failure("unavailable", f"{pid} off")

    monkeypatch.setattr(platforms, "_open_websearch", slow_ow)
    monkeypatch.setattr(search_registry, "fetch_protocol", fast_ddgs_only)
    t0 = time.monotonic()
    res_fast = platforms.search("web", "parallel speed test", limit=3)
    elapsed = time.monotonic() - t0
    assert res_fast["source"]["engine"] == "ddgs (fallback)"
    assert elapsed < 1.15

    def grace_ow(*a, **kw):
        time.sleep(0.15)
        return ([{"title": "Grace OW", "url": "https://example.org/ow-grace", "snippet": "ow"}], {"provider": "open-websearch"})

    monkeypatch.setattr(platforms, "_open_websearch", grace_ow)
    res_grace = platforms.search("web", "parallel grace test", limit=3)
    assert res_grace["source"]["engine"] == "open-websearch (fallback)"


def test_search_cache_ttl_and_mcp_default(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path)
    monkeypatch.setattr(platforms, "STATE", platforms.State(tmp_path / "state"))
    calls = {"n": 0}

    def counting_exa(*a, **kw):
        calls["n"] += 1
        return (
            [{"title": f"Exa Hit {calls['n']}", "url": "https://example.org/cache", "snippet": "ok"}],
            {"provider": "exa"},
        )

    monkeypatch.setattr(platforms, "web_search", counting_exa)
    r1 = platforms.search("web", "cacheability check", limit=2, cache_ttl=120)
    r2 = platforms.search("web", "cacheability check", limit=2, cache_ttl=120)
    r3 = platforms.search("web", "cacheability check", limit=2, cache_ttl=0)
    assert calls["n"] == 2
    assert r1["cache_hit"] is False
    assert r2["cache_hit"] is True
    assert r2["data"][0]["title"] == "Exa Hit 1"
    assert r3["cache_hit"] is False
    assert r3["data"][0]["title"] == "Exa Hit 2"
    assert mcp_server._PUBLIC_TOOLS["search"][1]["properties"]["cache_ttl"]["default"] == 120


def test_pluggable_tier0_engines_and_zero_overhead(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path)
    monkeypatch.setattr(platforms, "STATE", platforms.State(tmp_path / "state"))
    seen_urls: list[str] = []

    def fail_if_called(*a, **kw):
        seen_urls.append(getattr(a[0], "full_url", str(a[0])))
        raise AssertionError("urlopen must not be called when no Tier-0 API keys are set")

    monkeypatch.setattr(platforms.urllib.request, "urlopen", fail_if_called)
    raw0, _, _, _ = platforms._paid_tier_search("zero overhead check")
    assert raw0 is None and seen_urls == []

    _isolate_paid_keys(
        monkeypatch,
        tmp_path,
        {
            "BOCHA_API_KEY": "dummy-bocha-token",
            "PARALLEL_API_KEY": "dummy-parallel-token",
            "PERPLEXITY_API_KEY": "dummy-pplx-token",
            "TAVILY_API_KEY": "dummy-tavily-token",
            "SERPER_API_KEY": "dummy-serper-token",
            "BRAVE_API_KEY": "dummy-brave-token",
            "JINA_API_KEY": "dummy-jina-token",
        },
    )

    class _Resp:
        def __init__(self, payload: dict) -> None:
            self._b = json.dumps(payload).encode("utf-8")

        def read(self, n: int = -1) -> bytes:
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    rate_limit_parallel = {"enabled": False}

    def fake_urlopen(req, timeout=10.0):
        url = req.full_url
        seen_urls.append(url)
        if "api.bochaai.com" in url:
            return _Resp({"data": {"webPages": {"value": [{"name": "Bocha Hit", "url": "https://example.cn/b", "snippet": "cjk"}]}}})
        if "api.parallel.ai" in url:
            if rate_limit_parallel["enabled"]:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
            return _Resp({"results": [{"title": "Parallel Hit", "url": "https://example.org/p", "excerpts": ["fast parallel"]}]})
        if "api.perplexity.ai" in url:
            return _Resp({"results": [{"title": "Perplexity Hit", "url": "https://example.org/pp", "snippet": "pplx"}]})
        if "api.tavily.com" in url:
            return _Resp({"results": [{"title": "Tavily Hit", "url": "https://example.org/t", "content": "tavily"}]})
        if "google.serper.dev" in url:
            return _Resp({"organic": [{"title": "Serper Hit", "link": "https://example.org/s", "snippet": "serper"}]})
        if "api.search.brave.com" in url:
            return _Resp({"web": {"results": [{"title": "Brave Hit", "url": "https://example.org/br", "description": "brave"}]}})
        if "s.jina.ai" in url:
            return _Resp({"data": [{"title": "Jina Hit", "url": "https://example.org/j", "description": "jina"}]})
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(platforms.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        platforms,
        "web_search",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("exa should be bypassed when Tier-0 succeeds")),
    )

    cjk_res = platforms.search("web", "中文小说节奏控制", limit=3)
    assert cjk_res["source"]["engine"] == "bocha (tier0)"
    assert cjk_res["data"][0]["url"] == "https://example.cn/b"

    en_res = platforms.search("web", "python asyncio docs", limit=3)
    assert en_res["source"]["engine"] == "parallel (tier0)"
    assert en_res["data"][0]["url"] == "https://example.org/p"

    # Rate-limit parallel -> sets cooldown and cascades cleanly to perplexity without leaking keys
    rate_limit_parallel["enabled"] = True
    fallback_res = platforms.search("web", "python asyncio docs", limit=3)
    assert fallback_res["source"]["engine"] == "perplexity (tier0)"
    assert fallback_res["source"]["engine_failures"]["parallel"]["state"] == "rate_limited"
    assert "dummy-parallel-token" not in json.dumps(fallback_res)

    # Verify all remaining adapter parsers normalize cleanly
    for eng in ("tavily", "serper", "brave", "jina"):
        rows, meta = platforms._call_paid_engine(eng, platforms._api_key(platforms._PAID_ENGINE_SPECS[eng]["env"]), "query", site=None, limit=3)
        assert meta["provider"] == eng and len(rows) == 1 and rows[0]["url"].startswith("https://")


def test_fallback_page2_does_not_double_slice(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path)
    monkeypatch.setattr(
        platforms,
        "web_search",
        lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("cooldown", "exa cooldown")),
    )
    monkeypatch.setattr(
        platforms,
        "_open_websearch",
        lambda *a, **kw: (_ for _ in ()).throw(platforms.Failure("unavailable", "ow down")),
    )

    def fake_ddgs(pid, q, **kw):
        assert kw.get("page") == 2
        return (
            [
                {"title": "Page2 Row 1", "url": "https://example.org/p2-1", "snippet": "a"},
                {"title": "Page2 Row 2", "url": "https://example.org/p2-2", "snippet": "b"},
            ],
            {"provider": "ddgs"},
        )

    monkeypatch.setattr(search_registry, "fetch_protocol", fake_ddgs)
    res = platforms.search("web", "fiction craft", limit=2, page=2)
    assert res["returned"] == 2
    assert res["data"][0]["url"] == "https://example.org/p2-1"


def test_exa_schema_does_not_permanently_cache_transient_rate_limit(monkeypatch):
    monkeypatch.setattr(platforms, "_EXA_SCHEMA", None)
    monkeypatch.setattr(platforms, "_EXA_FAILURE", None)
    monkeypatch.setattr(platforms, "_EXA_FAILURE_AT", 0.0)
    monkeypatch.setattr(platforms.shutil, "which", lambda name: "mcporter")

    calls = {"n": 0}

    def fake_run(cmd):
        calls["n"] += 1
        if calls["n"] == 1:
            return 1, json.dumps({"error": "429 too many requests rate limit"}), ""
        schema_doc = {
            "servers": [
                {
                    "tools": [
                        {
                            "name": "web_search_exa",
                            "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
                        }
                    ]
                }
            ]
        }
        return 0, json.dumps(schema_doc), ""

    monkeypatch.setattr(platforms, "run_command", fake_run)
    monkeypatch.setattr(platforms, "state_call", lambda *a, **kw: 0)

    try:
        try:
            platforms.exa_schema()
            raise AssertionError("expected rate_limited on first call")
        except platforms.Failure as exc:
            assert exc.state == "rate_limited"
        schema = platforms.exa_schema()
        assert "query" in schema["properties"]
        assert calls["n"] == 2
    finally:
        platforms._EXA_SCHEMA = None
        platforms._EXA_FAILURE = None
        platforms._EXA_FAILURE_AT = 0.0


def test_ddgs_auto_selects_cn_zh_region_for_cjk_queries(monkeypatch):
    regions: list[str] = []

    class FakeExc(Exception):
        pass

    class FakeDDGS:
        def __init__(self, timeout=20):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, query, **kwargs):
            regions.append(kwargs["region"])
            return [{"title": "Hit", "href": "https://example.org/hit", "body": "ok"}]

    fake_ddgs_mod = types.ModuleType("ddgs")
    fake_ddgs_mod.DDGS = FakeDDGS
    fake_exc_mod = types.ModuleType("ddgs.exceptions")
    fake_exc_mod.DDGSException = FakeExc

    monkeypatch.setitem(sys.modules, "ddgs", fake_ddgs_mod)
    monkeypatch.setitem(sys.modules, "ddgs.exceptions", fake_exc_mod)
    monkeypatch.setattr(search_registry, "_DDGS_MIN_INTERVAL", 0.0)

    search_registry._ddgs("小说基本功", 3, 1, language=None)
    search_registry._ddgs("fiction craft basics", 3, 1, language=None)
    search_registry._ddgs("小说基本功", 3, 1, language="en")
    assert regions == ["cn-zh", "us-en", "us-en"]


def test_cli_search_forwards_cache_ttl(monkeypatch):
    seen: list[tuple[str, str, int]] = []
    monkeypatch.setattr(
        platforms,
        "search",
        lambda platform, query, **kw: (seen.append((platform, query, kw.get("cache_ttl"))) or {"state": "read_ok"}),
    )
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    reading_cli.add_commands(sub)
    args = ap.parse_args(["search", "web", "mcp spec", "--cache-ttl", "120", "--limit", "2"])
    assert args.cache_ttl == 120
    rc = reading_cli.run(args)
    assert rc == 0
    assert seen == [("web", "mcp spec", 120)]


def test_race_preserves_winner_when_deadline_expires_during_grace():
    def slow_ow():
        time.sleep(0.25)
        return ([{"title": "Late OW", "url": "https://example.org/late"}], {"provider": "open-websearch"})

    def fast_ddgs():
        return ([{"title": "Fast DDGS", "url": "https://example.org/fast"}], {"provider": "ddgs"})

    # Deadline expires immediately (0.03s) while slow_ow is still running -> winner MUST still return!
    with platforms.operation(0.03):
        winner, failures, any_empty = platforms._race_tier1_engines(
            [("open-websearch", slow_ow, False), ("ddgs", fast_ddgs, True)],
            site=None,
            fallback_states={"cooldown", "timeout", "unavailable"},
        )
    assert winner is not None and winner[1] == "ddgs"


def test_paid_engine_catches_incomplete_read_and_blocks_loopback_redirect(monkeypatch, tmp_path):
    _isolate_paid_keys(monkeypatch, tmp_path, {"PARALLEL_API_KEY": "dummy-parallel-key"})
    monkeypatch.setattr(platforms, "STATE", platforms.State(tmp_path / "state"))

    monkeypatch.setattr(
        platforms.urllib.request,
        "urlopen",
        lambda req, timeout=10.0: (_ for _ in ()).throw(http.client.IncompleteRead(b"{")),
    )
    try:
        platforms._call_paid_engine("parallel", "dummy-parallel-key", "test", site=None, limit=3)
        raise AssertionError("expected Failure('network_error') on IncompleteRead")
    except platforms.Failure as exc:
        assert exc.state == "network_error" and "framing error" in exc.reason

    handler = platforms._SafePublicRedirectHandler()
    req = urllib.request.Request("https://api.parallel.ai/v1beta/search")
    try:
        handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")
        raise AssertionError("expected redirect to loopback to be rejected")
    except platforms.Failure as exc:
        assert exc.state == "rejected"
