"""L3 Search tests: 59-platform catalog, openserp JSON object fix, Exa required `objective` fix, true Per-Source RRF, Rust rensa dedup, BanditRouter, and deep_research v2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def test_59_platform_catalog_and_route_url():
    from wsc.search.catalog import PLATFORM_CATALOG, list_all_platforms, route_url

    assert len(PLATFORM_CATALOG) == 59
    listing = list_all_platforms()
    assert listing["count"] == 59 and "github" in listing["platforms"] and "arxiv" in listing["platforms"]

    r_gh = route_url("https://github.com/lancedb/lancedb")
    assert r_gh["ok"] and r_gh["platform"] == "github" and r_gh["transport"] == "gh_cli"

    r_zh = route_url("https://www.zhihu.com/question/12345")
    assert r_zh["ok"] and r_zh["platform"] == "zhihu" and r_zh["recommended_engine"] == "ego"


def test_openserp_json_object_and_exa_objective_and_no_cmd_shim(monkeypatch):
    from wsc.search import providers

    # Regression for P1 openserp bug: JSON object containing `"engines_requested": ["bing"]` AND `"results": [...]`
    sample_openserp = json.dumps({
        "query": "lancedb",
        "meta": {"engines_requested": ["bing"]},
        "results": [{"title": "LanceDB Docs", "url": "https://docs.lancedb.com/", "description": "Vector DB"}],
    }).encode("utf-8")
    monkeypatch.setattr(providers, "find_bin", lambda *a, **kw: "/usr/bin/openserp")
    monkeypatch.setattr(providers, "run_cmd", lambda cmd, **kw: (0, sample_openserp, b""))
    rows = providers.search_openserp("lancedb", 5)
    assert len(rows) == 1 and rows[0]["url"] == "https://docs.lancedb.com/"

    # Regression for P1 Exa bug: must pass required `objective` param & never invoke `.cmd`
    seen_cmd: list[list[str]] = []

    def _fake_mcporter(cmd, **kw):
        seen_cmd.append(list(cmd))
        return 0, json.dumps({"results": [{"title": "Exa Hit", "url": "https://exa.ai/docs", "snippet": "Semantic search"}]}).encode("utf-8"), b""

    monkeypatch.setattr(providers, "_mcporter_cmd", lambda: ["/usr/bin/node", "/opt/mcporter/cli.js"])
    monkeypatch.setattr(providers, "run_cmd", _fake_mcporter)
    exa_rows = providers.search_mcporter("lancedb hybrid", 5, tool="exa.web_search_exa")
    assert len(exa_rows) == 1 and seen_cmd
    assert not seen_cmd[0][0].lower().endswith(".cmd")
    arg_payload = json.loads(seen_cmd[0][-1])
    assert "objective" in arg_payload and len(arg_payload["objective"]) > 5


def test_true_per_source_rrf_rensa_dedup_and_bandit(tmp_path: Path):
    from wsc.search.bandit import BanditRouter
    from wsc.search.fusion import fuse_and_deduplicate

    # Engine B's #1 must tie with Engine A's #1 (true Per-Source RRF, not flat list rank bias!)
    grouped = {
        "src_a": [{"title": "A1", "url": "https://a1.example.org/p", "snippet": "alpha one unique text"} for _ in range(1)]
        + [{"title": f"A{i}", "url": f"https://a{i}.example.org/p", "snippet": f"alpha filler {i}"} for i in range(2, 12)],
        "src_b": [{"title": "B1", "url": "https://b1.example.org/p", "snippet": "beta one unique text"}],
    }
    fused = fuse_and_deduplicate(grouped)
    scores = {r["url"]: r["rrf_score"] for r in fused}
    assert scores["https://a1.example.org/p"] == scores["https://b1.example.org/p"]

    # Rust rensa CJK near-duplicate dedup
    deduped = fuse_and_deduplicate([
        {"title": "微服务架构容器内存溢出排查完整指南", "url": "https://a.example.org/1", "snippet": "生产环境容器触发内存限制退出码排查方法总结", "source": "s1"},
        {"title": "微服务架构容器内存溢出排查完整指南", "url": "https://b.example.org/1", "snippet": "生产环境容器触发内存限制退出码排查方法总结", "source": "s1"},
        {"title": "意大利面食谱大全", "url": "https://c.example.org/2", "snippet": "水开加盐煮面八分钟配橄榄油罗勒", "source": "s1"},
    ])
    assert len(deduped) == 2

    # BanditRouter prefers high-reward arm
    br = BanditRouter(tmp_path / "bandit.db")
    for _ in range(4):
        br.record("good", bucket="en", rows=[{"url": f"https://d{i}.org/x", "snippet": "long useful snippet " * 3} for i in range(5)], elapsed_sec=0.5)
        br.record("bad", bucket="en", rows=[], elapsed_sec=12.0)
    assert br.rank_arms(["bad", "good"], bucket="en")[0] == "good"


def test_deep_research_v2_multi_round(monkeypatch):
    import importlib
    from wsc.kernel.models import Page

    dr = importlib.import_module("wsc.search.deep_research")

    calls = [0]

    def _fake_search(q, **kw):
        calls[0] += 1
        return {"ok": True, "sources": ["ddgs"], "results": [{"title": f"Doc {calls[0]}", "url": f"https://docs.example.org/r{calls[0]}", "snippet": "info"}]}

    monkeypatch.setattr(dr, "federated_search", _fake_search)
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, engine="http", title="Doc", markdown="Detailed technical body " * 10))

    res = dr.deep_research("LanceDB hybrid", rounds=2, schema_version=2)
    assert res["ok"] and res["schema_version"] == 2 and len(res["rounds"]) == 2 and len(res["citations"]) == 2


def test_github_terms_and_bounded_readme_recall(monkeypatch):
    from wsc.search import providers

    calls = []
    hit = b'[{"fullName":"demo/paper","url":"https://github.com/demo/paper"}]'

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs["timeout"]))
        return 0, hit if "--match" in cmd else b"[]", b""

    monkeypatch.setattr(providers, "find_bin", lambda *args: "gh.exe")
    monkeypatch.setattr(providers, "run_cmd", run)
    rows = providers.search_github("白墨 刀线", 4)
    assert len(calls) == 2 and calls[0][0][-3:] == ["--", "白墨", "刀线"]
    assert calls[1][0][-5:] == ["--match", "name,description,readme", "--", "白墨", "刀线"]
    assert 0 < calls[1][1] <= calls[0][1] <= 15
    assert rows[0]["match_scope"].endswith("readme")
    calls.clear()
    providers.search_github('C# "white ink" in:readme --help', 4)
    assert len(calls) == 1 and calls[0][0][-5:] == ["--", "C#", "white ink", "in:readme", "--help"]
    providers.search_github("hello world", 4, source="firstparty:github")
    assert len(calls) == 2
    providers.search_github('6" acrylic', 4)
    assert calls[-1][0][-3:] == ["--", '6"', "acrylic"]


def test_github_no_expansion_after_error_or_cancel(monkeypatch):
    import threading
    from wsc.search import providers

    called = []
    cancel = threading.Event()
    monkeypatch.setattr(providers, "find_bin", lambda *args: "gh.exe")

    def run(cmd, **kwargs):
        called.append(cmd)
        if len(called) == 1:
            return 1, b"[]", b""
        cancel.set()
        return 0, b"[]", b""

    monkeypatch.setattr(providers, "run_cmd", run)
    for _ in range(3):
        assert not providers.search_github("one two", 3, cancel_event=cancel)
    assert len(called) == 2


def test_explicit_site_and_case_sensitive_lookup():
    from wsc.search.providers import clean_rows
    from wsc.search.deep_research import _cache_key

    target = {"title": "Async Python", "url": "https://blog.csdn.net/author/123"}
    others = [dict(target, url="https://other.csdn.net/123"), dict(target, url="http://127.0.0.1/")]
    rows = clean_rows([target, *others], query="site:blog.csdn.net Async Python", source="test")
    assert [r["url"] for r in rows] == [target["url"]]
    assert not clean_rows([target], query="-site:blog.csdn.net Async Python", source="test")
    assert _cache_key("AbC123", "web", 5, ()) != _cache_key("abc123", "web", 5, ())


def test_site_filter_before_ranking_with_mixed_hosts(monkeypatch):
    import importlib

    dr = importlib.import_module("wsc.search.deep_research")
    hosts = ("other.example.org", "blog.csdn.net.example.org", "blog.csdn.net", "en.blog.csdn.net")
    rows = [{"url": f"https://{host}/item", "title": host} for host in hosts]
    monkeypatch.setattr(dr, "search_ddgs", lambda q, n: rows)
    monkeypatch.setattr(dr, "rerank", lambda q, items, top_k: (items[:top_k], "test"))
    for term in ("oral history", "口述史"):
        result = dr.federated_search("site:blog.csdn.net " + term, limit=2, engines=("ddgs",), cache_ttl=0)
        assert [r["url"] for r in result["results"]] == [r["url"] for r in rows[2:]]


def test_distinct_titles_under_shared_boilerplate():
    from wsc.search.fusion import fuse_and_deduplicate

    titles = ["機械学習", "カタカナ", "기계학습", "영상인식", "Dataset A", "Dataset B", "Dataset B"]
    rows = [dict(title=t, url=f"https://example.org/{i}", snippet="Open source research dataset 2026 " * 6)
            for i, t in enumerate(titles)]
    assert [r["title"] for r in fuse_and_deduplicate(rows)] == titles[:-1]


def test_research_uses_only_readable_sources_and_stops_on_repeat(monkeypatch):
    import importlib
    from wsc.kernel.models import Page

    dr = importlib.import_module("wsc.search.deep_research")
    pages = [
        Page(url="https://example.org/1", status=403, title="Forbidden", error="blocked"),
        Page(url="https://example.org/2", status=200, title="Other", markdown="bad", meta={"text_quality": "low"}),
        Page(url="https://example.org/3", status=200, title="アクリルスタンド 入稿", markdown="sample"),
    ]
    by_url = {p.url: p for p in pages}
    monkeypatch.setattr(dr, "federated_search", lambda q, **kw: {"ok": True, "results": [{"url": u} for u in by_url]})
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: by_url[u])
    result = dr.deep_research("アクリルスタンド", rounds=3)
    assert [r["query"] for r in result["rounds"]] == ["アクリルスタンド", "アクリルスタンド 入稿"]
    assert [c["url"] for c in result["citations"]] == [pages[2].url]
    assert [f["error"] for f in result["failed_fetches"]] == ["blocked", "low"]


def test_followup_keeps_title_context_and_limits_long_unsegmented_text():
    from wsc.search.deep_research import _derive_followup_query

    def refine(q, title, body="body"):
        return _derive_followup_query(q, [dict(title=title, status=200, markdown=body)])

    assert refine("pattern", "The making of cast paper") == "pattern The making of cast paper"
    title = "口述史从老作坊的清晨谈起一名老师傅讲述铸纸工艺如何从传统手艺变成现代展览艺术"
    assert refine("口述史", title, "我跟父亲学的是铸纸工艺。") == "口述史 铸纸工艺"
    assert refine("字形", "字形") == "字形"


@pytest.mark.parametrize("winner", [5, 6])
def test_research_reads_remaining_hits_without_another_search(monkeypatch, winner):
    import importlib
    from wsc.kernel.models import Page

    dr = importlib.import_module("wsc.search.deep_research")
    urls = [f"https://example.org/{n}" for n in range(1, winner + 1)]
    searches = []

    def search(q, **kwargs):
        searches.append(q)
        return {"ok": True, "results": [{"url": u} for u in urls]}

    def fetch(u, **kwargs):
        assert kwargs["respect_robots"] is True
        if u == urls[-1]:
            return Page(url=u, status=200, markdown="source")
        return Page(url=u, status=404, error="404")

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    result = dr.deep_research("Release", rounds=2)
    assert [c["url"] for c in result["citations"]] == urls[-1:]
    assert [r["fetched"] for r in result["rounds"]] == [4, winner - 4]
    assert [p["url"] for p in result["fetched"]] == urls
    assert searches == ["Release"] and len(result["search_hits"]) == winner
    for options in ({"schema_version": 1}, {"rounds": 1}, {"max_fetch": 0}):
        assert len(dr.deep_research("Release", **options)["fetched"]) == (0 if "max_fetch" in options else 4)


def test_platform_fallback_keeps_only_requested_hosts(monkeypatch):
    import importlib

    dr = importlib.import_module("wsc.search.deep_research")
    hosts = ["github.com.other.org", "notgithub.com", "notes.example.org", "github.com", "docs.github.com"]
    rows = [{"url": f"https://{h}/a", "title": h} for h in hosts]
    monkeypatch.setattr(dr, "search_platform_cli", lambda *a: [])
    monkeypatch.setattr(dr, "search_ddgs", lambda *a: rows)
    monkeypatch.setattr(dr, "rerank", lambda q, items, top_k: (items[:top_k], "test"))
    for query, expected in [("Release", hosts[-2:]), ("site:docs.github.com Release", hosts[-1:])]:
        result = dr.federated_search(query, platform="github", limit=2, cache_ttl=0)
        assert [r["title"] for r in result["results"]] == expected


def test_site_idna_and_final_host_control_citations_and_followups(monkeypatch):
    import importlib
    from wsc.kernel.models import Page
    from wsc.search.providers import matches_site, target_sites

    dr = importlib.import_module("wsc.search.deep_research")
    ascii_host = "xn--fsqu00a.xn--fiqs8s"
    assert matches_site("例子.中国", target_sites("site:" + ascii_host))
    assert not matches_site("fass.de", target_sites("site:faß.de"))
    query = "site:例子.中国 Release"
    urls = [f"https://{ascii_host}/{i}" for i in range(3)]
    monkeypatch.setattr(dr, "search_ddgs", lambda *a: [{"title": u, "url": u} for u in urls])
    monkeypatch.setattr(dr, "rerank", lambda q, items, top_k: (items, "test"))
    search = dr.federated_search(query, engines=("ddgs",), cache_ttl=0)
    assert len(search["results"]) == 3
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: search)
    outside = f"https://{ascii_host}.example.org/a"
    inside = f"https://docs.{ascii_host}/a"
    pages = {
        urls[0]: Page(url=outside, status=200, title="Wrong", markdown="outside"),
        urls[1]: Page(url=urls[1], status=200, title="Wrong", markdown="outside", meta={"final_url": outside}),
        urls[2]: Page(url=inside, status=200, title="Archive", markdown="original"),
    }
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: pages[u])
    result = dr.deep_research(query)
    assert [c["url"] for c in result["citations"]] == [inside]
    assert [r["query"] for r in result["rounds"]] == [query, query + " Archive"]
    assert [f["error"] for f in result["failed_fetches"]] == ["off_site"] * 2


def test_research_does_not_invent_sources_or_repeat_exhausted_queries(monkeypatch):
    import importlib
    from wsc.kernel.models import Page

    dr = importlib.import_module("wsc.search.deep_research")
    url = "https://example.org/doc"
    rows = []
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": rows})
    page = Page(url=url, engine="obscura", status=200, markdown="lead")
    monkeypatch.setattr(dr, "fetch", lambda *a, **kw: page)
    empty = dr.deep_research("Release", rounds=3)
    assert len(empty["rounds"]) == 1 and not empty["citations"] and not empty["fetched"]
    rows.extend([{"url": url}] * 5)
    result = dr.deep_research("site:example.org Release", rounds=3)
    assert len(result["rounds"]) == 1 and not result["citations"]
    assert result["failed_fetches"][0]["error"] == "unverified_final_url"
    assert len(dr.deep_research("Release")["citations"]) == 1
    page.status = 302
    redirect = dr.deep_research("Release")
    assert not redirect["citations"] and redirect["failed_fetches"][0]["error"] == "unresolved_redirect"


def test_out_of_scope_primary_and_redirect_aliases(monkeypatch):
    import importlib
    from wsc.kernel.models import Page

    dr = importlib.import_module("wsc.search.deep_research")
    outside = {"url": "https://github.com.other.org/a"}
    alias = {"url": "https://docs.github.com/old"}
    original = {"url": "https://github.com/project/repo"}
    primary = [outside]
    calls = []
    monkeypatch.setattr(dr, "search_platform_cli", lambda *a: primary)
    monkeypatch.setattr(dr, "search_ddgs", lambda q, n: calls.append(q) or [original])
    monkeypatch.setattr(dr, "rerank", lambda q, items, top_k: (items, "test"))
    for expected in (original, alias):
        result = dr.federated_search("Release", platform="github", cache_ttl=0)
        assert [row["url"] for row in result["results"]] == [expected["url"]]
        primary[:] = [alias]
    assert calls == ["site:github.com Release"]

    def fetch(u, **kwargs):
        return Page(url=u, status=200, markdown="same", meta={"final_url": original["url"]})

    monkeypatch.setattr(dr, "fetch", fetch)
    for query in ("Release", "site:github.com Release"):
        hits = [alias, original, original]
        if query.startswith("site:"):
            hits.append(outside)
        monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": hits})
        for cap in (1, 2):
            dossier = dr.deep_research(query, max_fetch=cap, rounds=3)
            assert len(dossier["rounds"]) == 1 and len(dossier["fetched"]) == cap
            assert [c["url"] for c in dossier["citations"]] == [original["url"]]


def test_qualified_fallback_and_unseen_source_budget(monkeypatch):
    import importlib
    from wsc.kernel.models import Page

    dr = importlib.import_module("wsc.search.deep_research")
    repo = "https://github.com/owner/name"
    urls = [f"https://docs.github.com/{p}" for p in "abcd"]
    monkeypatch.setattr(dr, "search_platform_cli", lambda *a: [{"url": repo}])
    monkeypatch.setattr(dr, "search_ddgs", lambda *a: [{"url": urls[0]}])
    monkeypatch.setattr(dr, "rerank", lambda q, items, top_k: (items, "test"))
    for query, target in [("Actions", repo), ("site:docs.github.com Actions", urls[0])]:
        result = dr.federated_search(query, platform="github", cache_ttl=0)
        assert [item["url"] for item in result["results"]] == [target]

    def fetch(u, **kwargs):
        return Page(url=urls[1] if u == urls[0] else u, status=200, markdown="source")

    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": [{"url": u} for u in urls]})
    dossier = dr.deep_research("Actions", max_fetch=1, rounds=3)
    assert [c["url"] for c in dossier["citations"]] == urls[1:]
