"""Evidence feedback uses only in-scope search results and existing reads."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
Q = "site:example.org SQLite WAL checkpoint starvation timeout"
U = [f"https://{c}.example.org/page" for c in "abcdef"]


@pytest.fixture
def pool(monkeypatch):
    titles = ["SQLite WAL", "WAL basics", "SQLite WAL again", "SQLite",
              "WAL checkpoint starvation", "SQLite timeout"]
    hits = [dict(url=u, source="index", title=t) for u, t in zip(U, titles, strict=True)]
    pages = {u: Page(url=u, status=200, markdown="SQLite WAL supports concurrent reads.") for u in U}
    pages[U[4]].markdown = "Checkpoint starvation can prevent a WAL from shrinking."

    def read(url, **kw):
        assert kw["respect_robots"] and url in pages
        return pages[url]

    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: {"ok": True, "results": hits})
    monkeypatch.setattr(dr, "fetch", read)
    return hits, pages


def test_explicit_gaps_from_real_excerpts_only(pool):
    hits, _ = pool
    hits.insert(4, dict(url="https://example.org.fake/page", title=Q))
    d = json.loads(research(Q, rounds=1))
    assert [c["url"] for c in d["citations"]] == U[:3] + [U[4]]
    assert d["citations"][-1]["discovery"]["reason"] == "uncovered_terms"
    coverage = d["evidence"]["coverage"]
    assert coverage["checks"] == [dict(input_url=U[4], sought=["checkpoint", "starvation"],
                                       found=["checkpoint", "starvation"])]
    assert coverage["next"] == {"url": U[5], "terms": ["timeout"]}
    assert U[5] in d["evidence"]["unread"] and "example.org.fake" not in render_brief(d)
    brief = research(Q, rounds=1, brief=True)
    assert "[4] 补到  checkpoint、starvation" in brief and "尚未读取" in brief


def test_one_read_is_too_early_to_displace_a_leading_result_on_snippet_alone(pool):
    hits, pages = pool
    pages[U[1]].markdown = "SQLite WAL checkpoint starvation timeout: the original measurements."
    # A later snippet advertises more query words but is not stronger evidence.
    result = dr.deep_research(Q, rounds=1, max_fetch=2)
    assert [p["url"] for p in result["fetched"]] == U[:2]
    assert not result["failed_fetches"]
    # A link in the actual material is stronger evidence than provider order.
    pages[U[0]].links = [hits[4]["url"]]
    linked = dr.deep_research(Q, rounds=1, max_fetch=2)
    assert [p["url"] for p in linked["fetched"]] == [U[0], U[4]]


@pytest.mark.parametrize("case", ["blocked", "mirror", "offsite", "bad_text", "fragment"])
def test_misleading_snippet_does_not_verify_a_missing_term(pool, case):
    _, pages = pool
    page = pages[U[4]]
    if case == "blocked":
        page.status = 403
    elif case == "mirror":
        page.meta = {"final_url": U[0]}
    elif case == "offsite":
        page.meta = {"final_url": "https://outside.invalid/"}
    elif case == "bad_text":
        page.meta = {"text_quality": "incomplete"}
    else:
        page.markdown = "SQLite download https://other.test/checkpoint/starvation"
    d = dr.deep_research(Q, rounds=1)
    assert len(d["fetched"]) == 4 and not d["evidence"]["coverage"]["checks"][0]["found"]
    assert "未能从节选核实" in render_brief(d)
    if case in {"blocked", "offsite", "bad_text"}:
        assert len(d["failed_fetches"]) == 1


def test_keep_scope_exact_titles_links_and_limits(pool):
    hits, pages = pool
    pages[U[0]].links = [U[3]]
    for q, extra in [(Q, {}), (Q, {"target": "SQLite"}), (Q, {"schema_version": 1})]:
        d = dr.deep_research(q, rounds=1, **extra)
        assert U[3] in [p["url"] for p in d["fetched"]]
    assert not dr.deep_research(Q, rounds=1, max_fetch=0)["fetched"]
    hits[4]["title"] = "checkpoint starvation timeout"
    pages[U[0]].links = []
    hits[5]["title"] = "site example org timeout"
    assert "coverage" not in dr.deep_research(Q, rounds=1)["evidence"]


def test_budget_one_reports_unread_lead_without_fetching_it(pool):
    hits, _ = pool
    hits.insert(1, dict(url="http://127.0.0.1/", title="SQLite checkpoint starvation timeout"))
    d = dr.deep_research(Q.removeprefix("site:example.org "), rounds=1, max_fetch=1)
    assert [p["url"] for p in d["fetched"]] == U[:1]
    assert d["evidence"]["coverage"]["next"]["url"] == U[4]


def test_chinese_and_secondary_passage(pool):
    hits, pages = pool
    pages[U[0]].markdown = "木版印刷需要准备纸张和版材。\n" + " " * 400 + "\n套色步骤需要事先做好标记。"
    hits[4]["title"] = "木版印刷 套色步骤"
    hits[5]["title"] = "木版印刷 对位"
    pages[U[5]].markdown = "木版印刷中，对位影响多色图案。"
    d = dr.deep_research("site:example.org 木版印刷 套色步骤 对位", rounds=1)
    assert "additional" in d["evidence"]["passages"][0]
    assert d["evidence"]["coverage"]["checks"][0]["found"] == ["对位"]
    assert d["citations"][-1]["url"] == U[5]
