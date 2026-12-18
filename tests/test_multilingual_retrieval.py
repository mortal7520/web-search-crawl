"""Use actual provider and research paths. All results and documents are local fixtures."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import providers
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")


def test_advertised_rows_and_indirect_navigation_do_not_consume_reads(monkeypatch):
    direct = "https://baike.baidu.com/item/项目"
    rows = [
        dict(url="https://www.baidu.com/baidu.php?u=opaque", title="promotion", type="ad"),
        dict(url="https://www.baidu.com/link?url=sealed", title="unresolved"),
        dict(url="https://example.org/promoted", title="promotion", ad=True),
        dict(url="https://example.org/other", title="promotion", type="ad", ad=False),
        dict(url="https://m.baidu.com/link?url=https%3A%2F%2Fother.example", title="next"),
        dict(url=direct, title="只读这篇项目说明", type="organic", ad=False),
    ]
    monkeypatch.setattr(providers, "find_bin", lambda *args: "openserp.exe")
    monkeypatch.setattr(providers, "run_cmd", lambda *_a, **_kw: (0, json.dumps({"results": rows}).encode(), b""))
    monkeypatch.setattr(dr, "rerank", lambda q, items, top_k: (items[:top_k], "passthrough"))
    seen = []

    def fetch(url, **opts):
        assert opts["respect_robots"]
        seen.append(url)
        return Page(url=url, status=200, markdown="这个项目有公开的说明书。", meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", fetch)
    search = dr.federated_search
    monkeypatch.setattr(dr, "federated_search", lambda q, **kw: search(q, **{**kw, "engines": ("openserp",)}))
    data = json.loads(research("项目说明", max_reads=3, rounds=1))
    assert seen == [direct]
    report = data["rounds"][0]["source_reports"]["openserp"]
    assert report["filtered"] == 5 and report["accepted"] == 1
    assert data["citations"][0]["url"] == direct
    assert "sealed" not in json.dumps(data)


@pytest.mark.parametrize("host,path", [
    ("otherbing.com", "/ck/a"), ("notbaidu.com", "/link"),
    ("news.baidu.com", "/link"), ("www.baidu.com", "/help/link"),
    ("www.bing.com", "/manual?example=/ck/a"), ("docs.example", "/baidu.php"),
    ("baike.baidu.com", "/item/baidu.php"),
])
def test_real_articles_and_query_parameters_survive(host, path):
    url = "https://" + host + path
    rows = providers.clean_rows([dict(url=url, title="文档")], query="查询文档", source="ddgs")
    assert rows[0]["url"] == url


@pytest.mark.parametrize("url", ["https://www.baidu.com/link?url=opaque", "https://www.baidu.com/baidu.php",
                                 "https://bing.com/ck/a?go=opaque", "https://WWW.BAIDU.COM./link/?url=q"])
def test_sponsored_or_unresolved_results_are_rejected_even_on_direct_search(url):
    rows = providers.clean_rows([dict(url=url)], query="新闻", source="openserp:baidu")
    assert rows == [] and rows.filtered == 1 and rows.state == "filtered"

@pytest.mark.parametrize("needs, identified", [([], False), (["sensor"], False), ([], True)])
def test_keyword_lookup_keeps_candidates_but_never_verifies_unrelated_prose(monkeypatch, needs, identified):
    a = "https://field.example/manual"
    title = "SignalBox manual" if identified else "Page"
    monkeypatch.setattr(dr, "federated_search", lambda *a0, **kw: dict(ok=True, results=[dict(url=a, title=title)]))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="Generic content about algorithms."))
    d = json.loads(research("SignalBox manual", rounds=1, max_reads=1, needs=needs))
    assert bool(d["citations"]) == (not needs and not identified)
    assert not d["research"]["anchors"] and not d["research"]["claims"]
    assert d["research"]["entailment"] == "unverified_without_model"

def candidates(monkeypatch, *, body="本站提供云图下载。", backend="flashrank_onnx", first_rank=0.02, second_rank=0.03, second_title="云图局部标注"):
    urls = ["https://guide.example/intro", "https://field.example/guide"]
    state = dict(queries=[], reads=[], first=urls[0], second=urls[1])
    hits = [dict(url=urls[0], title="云图下载", rrf_score=first_rank, score=.999942),
            dict(url=urls[1], title=second_title, rrf_score=second_rank, score=.999938)]

    def index(q, **kw):
        state["queries"].append(q)
        return dict(ok=True, reranker=backend, results=hits)

    def fetch(url, **kw):
        state["reads"].append(url)
        assert kw["respect_robots"]
        return Page(url=url, status=200, title="全套云图，限时特惠",
                    markdown="云图可以标注局部特征。" if url == urls[1] else body)

    monkeypatch.setattr(dr, "federated_search", index)
    monkeypatch.setattr(dr, "fetch", fetch)
    return state


def test_broader_second_title_with_better_native_rank_can_recover_a_single_slot(monkeypatch):
    s = candidates(monkeypatch)
    d = json.loads(research("怎么在云图上做局部标注", rounds=1, max_reads=1))
    assert s["reads"] == [s["second"]]
    source = d["citations"][0]["discovery"]
    assert source["rank"] == 2 and source["reason"] == "title_coverage"
    assert d["research"]["entailment"] == "unverified_without_model"


@pytest.mark.parametrize("args", [
    dict(backend="rtx_vulkan:Qwen3-Reranker-0.6B"), dict(backend="passthrough"),
    dict(second_rank=0.01), dict(second_rank=0.02),
    dict(second_title="局部标注工具"), dict(second_title="云图推荐"),
])
def test_disagreement_ties_and_other_rankers_preserve_original_choice(monkeypatch, args):
    s = candidates(monkeypatch, **args)
    d = json.loads(research("怎么在云图上做局部标注", rounds=1, max_reads=1))
    assert s["reads"] == [s["first"]] and len(d["citations"]) == 1


@pytest.mark.parametrize("body", ["本站提供云图下载。", "本站为所有读者提供云图下载，敬请咨询。"])
def test_partial_hit_does_not_rewrite_the_query_with_marketing_material(monkeypatch, body):
    s = candidates(monkeypatch, body=body, backend="passthrough")
    d = json.loads(research("怎么在云图上做局部标注", max_fetch=1, rounds=2, max_reads=2))
    assert s["queries"] == ["怎么在云图上做局部标注"]
    assert s["reads"] == [s["first"], s["second"]]
    assert d["rounds"][1]["action"] == "remaining"


@pytest.mark.parametrize("case", ["site", "single", "explicit", "compare", "english", "budget"])
def test_title_selection_does_not_override_scope(case, monkeypatch):
    s = candidates(monkeypatch)
    q = "怎么在云图上做局部标注"
    props = dict(max_reads=1, rounds=1)
    if case == "site":
        q = "site:guide.example " + q
    elif case == "single":
        props["limit"] = 1
    elif case == "explicit":
        props["needs"] = ["标注"]
    elif case == "compare":
        props["purpose"] = "compare"
    elif case == "english":
        q = "mapping cloud shape"
    else:
        props["max_reads"] = 0
    d = json.loads(research(q, **props))
    assert s["reads"] == ([] if case == "budget" else [s["first"]])
    assert not d["research"]["findings"]


def test_changing_the_read_order_does_not_lose_the_first_title(monkeypatch):
    s = candidates(monkeypatch)
    d = json.loads(research("怎么在云图上做局部标注", rounds=1, max_reads=2))
    assert s["reads"] == [s["second"], s["first"]]
    assert [r["url"] for r in d["search_hits"]] == [s["first"], s["second"]]
    assert len(d["research"]["reads"]["attempts"]) == 2
