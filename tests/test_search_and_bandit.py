"""L3 Search tests: 59-platform catalog, openserp JSON object fix, Exa required `objective` fix, true Per-Source RRF, Rust rensa dedup, BanditRouter, and deep_research v2."""

from __future__ import annotations

import json
from pathlib import Path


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
