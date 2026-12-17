"""Two choices must not silently inherit each other's constraints."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.qualifications import comparison_subjects
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
ONE, TWO = "https://first.example/a", "https://second.example/b"
Q = "LUMA vs VELA parallel imports"
A = "LUMA supports parallel imports."
B = "VELA can only run parallel imports in one session."
NOTICE = "# Redirecting…\n\n[Click here if you are not redirected.](https://other.example/destination)"


@pytest.fixture
def pool(monkeypatch):
    bodies, reads = {ONE: A, TWO: B}, []

    def fetch(url, **opts):
        assert opts["respect_robots"] and opts["exact_url"]
        reads.append(url)
        return Page(url=url, status=200, markdown=bodies[url], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("closed pool"))
    return bodies, reads


def test_no_transfer_of_constraints_between_products(pool):
    bodies, reads = pool
    result = json.loads(research(Q, sources=[TWO, ONE]))
    e = result["evidence"]
    assert "applicability" not in e and "missing_option_conditions" in e["gaps"]
    left, right = e["options"]
    assert left["subject"] == "LUMA" and "qualification" not in left
    assert right["subject"] == "VELA" and "capability" not in right
    for passage, url in ((left["capability"], ONE), (right["qualification"], TWO)):
        assert passage["url"] == url
        assert bodies[url][passage["start"]:passage["end"]] == passage["excerpt"]
    brief = render_brief(result)
    assert "未定位到该项" in brief and "[1] 条件线索" in brief and "[2] 功能线索" in brief
    assert sorted(reads) == [ONE, TWO]


def test_late_restriction_after_many_alternatives_survives(pool):
    bodies, _ = pool
    first = "LUMA can only import one item per process."
    bodies[ONE] = ("LUMA requires a plugin for parallel imports.\n\n" * 180 + B + "\n\n" + first)
    bodies[TWO] = "LUMA requires lock files for parallel imports."
    result = dr.deep_research(Q, sources=[ONE, TWO])
    left, right = result["evidence"]["options"]
    assert left["qualification"]["excerpt"] == first
    assert right["qualification"]["excerpt"] == B
    assert right["qualification"]["start"] > 6000


def test_unrelated_boundary_loses_to_matching_condition(pool):
    bodies, _ = pool
    condition = "LUMA requires storage for parallel imports."
    bodies[ONE] = "LUMA is limited to one screen.\n\n" + condition
    e = dr.deep_research(Q, sources=[ONE, TWO])["evidence"]
    assert e["options"][0]["qualification"]["excerpt"] == condition


def test_no_inferred_subject_from_link_or_comparison_or_code(pool):
    bodies, _ = pool
    bodies[ONE] = ("LUMA and VELA cannot run parallel imports.\n\n"
                   "The [programme](https://example.org/LUMA) requires parallel imports.\n\n"
                   "~~~\nLUMA requires parallel imports.\n~~~\n\n"
                   "SUPERLUMA does not support parallel imports.")
    e = dr.deep_research(Q, sources=[ONE, TWO])["evidence"]
    assert e["options"][0] == {"subject": "LUMA"}


def test_name_overlap_is_not_topic_verification(pool):
    bodies, _ = pool
    bodies[ONE] = "LUMA requires a desktop system."
    result = dr.deep_research("LUMA 和 VELA 并行导入", sources=[ONE, TWO])
    assert "option_topic_unverified" in result["evidence"]["gaps"]
    assert "仅名称重合" in render_brief(result)


def test_notice_is_a_failed_read_never_a_new_target(pool):
    bodies, reads = pool
    bodies[ONE] = NOTICE
    bodies[TWO] = NOTICE + "\n\n" + B
    result = dr.deep_research(Q, sources=[ONE, TWO])
    assert [x["url"] for x in result["citations"]] == [TWO]
    assert result["failed_fetches"][0]["error"] == "unresolved_redirect"
    assert "只收到跳转提示" in render_brief(result)
    assert sorted(reads) == [ONE, TWO]


@pytest.mark.parametrize("q", ["北京和平饭店", "site:alpha.example original", "AA vs AA", "Salt AND eggs"])
def test_no_false_pairs(q):
    assert not comparison_subjects(q)


def test_no_spaces_between_latin_and_chinese(pool):
    assert comparison_subjects("请比较LUMA和VELA支持情况") == ("LUMA", "VELA")
    assert comparison_subjects("LUMA vs VELA支持情况") == ("LUMA", "VELA")
    bodies, _ = pool
    bodies[ONE] = "甲工具支持横向安装，安装时必须固定在墙面。"
    bodies[TWO] = "乙工具不支持在玻璃墙上横向安装。"
    e = dr.deep_research("甲工具 和 乙工具 横向安装", sources=[ONE, TWO])["evidence"]
    assert [r["qualification"]["url"] for r in e["options"]] == [ONE, TWO]


@pytest.mark.parametrize("feature", ["API", "PDF", "HTTP2"])
def test_feature_identifiers_are_topic_terms(pool, feature):
    bodies, _ = pool
    bodies[ONE] = f"LUMA supports {feature} exports."
    bodies[TWO] = f"VELA does not support {feature} exports."
    e = dr.deep_research(f"LUMA vs VELA {feature}", sources=[ONE, TWO])["evidence"]
    assert "option_topic_unverified" not in e["gaps"]
    a, b = e["options"]
    assert a["capability"]["topic_matches"] == b["qualification"]["topic_matches"] == [feature.lower()]


def test_no_empty_comparison_when_no_usable_leads(pool):
    bodies, _ = pool
    bodies[ONE] = bodies[TWO] = NOTICE
    result = dr.deep_research(Q, sources=[ONE, TWO])
    assert not result["ok"] and "options" not in result["evidence"]
    assert "missing_option_conditions" in result["evidence"]["gaps"]


def test_research_spends_followup_on_missing_subject_without_dropping_site(monkeypatch):
    queries = []
    urls = [f"https://docs.example/{i}" for i in range(3)]
    texts = ["LUMA requires a local worker for parallel imports.",
             "VELA does not support the audio plugin.", B]

    def search(q, **kwargs):
        queries.append(q)
        return {"ok": True, "results": [{"url": u} for u in (urls[:2] if len(queries) == 1 else urls[2:])]}

    def read(url, **opts):
        return Page(url=url, status=200, markdown=texts[urls.index(url)], meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    q = "site:docs.example " + Q
    result = dr.deep_research(q, max_fetch=2)
    assert queries == [q, 'site:docs.example LUMA vs "VELA" parallel imports documentation']
    assert result["evidence"]["options"][1]["qualification"]["url"] == urls[2]
    assert len(result["fetched"]) == 3


def test_reject_named_but_irrelevant_condition_in_same_language(pool):
    bodies, _ = pool
    bodies[ONE] = "甲工具不能将一个新的加密组件链接到程序中。"
    bodies[TWO] = "乙工具支持多个进程写入，但是必须保证串行写入。"
    e = dr.deep_research("甲工具 和 乙工具 能让多个进程同时写入吗", sources=[ONE, TWO])["evidence"]
    assert e["options"][0] == {"subject": "甲工具"}
    assert e["options"][1]["qualification"]["url"] == TWO
