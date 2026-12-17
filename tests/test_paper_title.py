"""The registry supplies a candidate. Both the abstract and the paper must agree."""
import importlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from wsc.kernel.models import Page
from wsc.search import papers
from wsc.search.brief import render_brief
from wsc.store import paper
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
NAME = "One Title: Five Examples"
Q = f"论文《{NAME}》中“not sent to search”在哪一页？"


def record(name):
    return {"id": "10.48550/arxiv.2304.12345", "attributes": {"titles": [{"title": name}], "version": "7"}}


@pytest.fixture
def office(monkeypatch):
    items = [record(NAME + " and other stories"), record(NAME)]
    conf = dict(total=2, title=NAME)
    calls = []

    def directory(url, **kw):
        calls.append("directory")
        assert kw["exact_url"] and kw["respect_robots"] and kw["engine"] == "http"
        assert parse_qs(urlsplit(url).query)["query"] == ['titles.title:"' + NAME + '"']
        return Page(url=url, status=conf.get("status", 200), meta=dict(final_url=url),
                    markdown=json.dumps(dict(data=items, meta=dict(total=conf["total"]))))

    def abstract(url, **kw):
        calls.append(url)
        v = url.split("/")[-1]
        return Page(url=url, status=200, title=f"[{v}] {conf['title']}", meta=dict(final_url=url),
                    markdown=f"arXiv:{v}\nLong enough abstract.")

    def pdf(v, phrase, column):
        calls.append(v)
        assert phrase == "not sent to search"
        return dict(ok=True, status=200, url="https://arxiv.org/pdf/" + v, excerpt=phrase,
                    matches=[dict(page=3, start=4, end=22, column=column)])

    monkeypatch.setattr(papers, "fetch", directory)
    monkeypatch.setattr(dr, "fetch", abstract)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("unexpected web search"))
    monkeypatch.setattr(paper, "read_paper", pdf)
    return items, conf, calls


@pytest.mark.parametrize("edition", ["", "的第 1 版"])
def test_title_to_page(office, edition):
    d = json.loads(research(Q.replace("》", "》" + edition)))
    v = "2304.12345v" + ("1" if edition else "7")
    assert d["ok"] and office[2] == ["directory", "https://arxiv.org/abs/" + v, v]
    assert d["rounds"][0]["fetched"] == len(d["fetched"]) == 3
    assert d["evidence"]["paper_lookup"]["exact"] == 1
    assert v + "#page=3" in render_brief(d)


@pytest.mark.parametrize("case", ["denied", "partial", "duplicate", "foreign", "mismatch", "missing", "invalid"])
def test_never_guess(office, case):
    rows, cfg, calls = office
    if case == "denied":
        cfg["status"] = 403
    if case == "partial":
        cfg["total"] = 30
    if case == "duplicate":
        rows[0] = record(NAME)
    if case == "foreign":
        rows[1]["id"] = "https://other.test/"
    if case == "mismatch":
        cfg["title"] += " Revised"
    if case == "missing":
        rows[1] = record("Not the same paper")
    if case == "invalid":
        rows[1]["attributes"]["version"] = "1/other"
    d = json.loads(research(Q))
    assert not d["ok"] and len(calls) == (2 if case == "mismatch" else 1)
    assert "#page=" not in render_brief(d)
    assert d["evidence"]["assessment"]["status"] == "unresolved"
    assert d["evidence"]["assessment"]["reads"] == len(calls)
    if case != "mismatch":
        assert d["evidence"]["halt"] == "unresolved_title"
        assert d["rounds"][0]["failed"] == len(d["failed_fetches"]) == 1
        assert d["paper_lookup"]["error"] == d["error"]
        assert "停止原因  题名未能唯一定位" in render_brief(d)
        assert "读取 1 次" in render_brief(d) and not d["evidence"]["assessment"]["supported_by"]


@pytest.mark.parametrize("opts", [dict(limit=2), dict(target="work"), dict(track="new"), dict(platform="github"),
                                   dict(sources=["https://example.com/"]), dict(schema_version=1)])
def test_constraints_before_any_requests(office, opts):
    assert not json.loads(research(Q, **opts))["ok"]
    assert not office[2]


def test_directory_abstract_and_pdf_share_one_read_allowance(office):
    _, _, calls = office
    for cap in (0, 1, 2):
        d = json.loads(research(Q, max_fetch=cap))
        assert d["error"] == "insufficient_read_budget" and not calls
    d = json.loads(research(Q, max_fetch=3))
    turn, = d["rounds"]
    assessment = d["evidence"]["assessment"]
    assert d["query"] == Q and assessment["required"] == "pdf_passage"
    assert turn["read_limit"] == turn["fetched"] == assessment["reads"] == len(calls) == 3
    assert turn["cited"] == len(d["citations"]) == 2 and not turn["unread"]
    assert assessment["status"] == turn["progress"] == "passage_located"
    assert not assessment["failed_reads"]
