"""Use synthetic records to test the full research contract without a PDF toolchain."""
import importlib
import json

import pytest

from wsc.kernel.archive import write_response
from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.store import paper
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
V = "1706.03762v1"
PDF = "https://arxiv.org/pdf/" + V
ABS = "https://arxiv.org/abs/" + V


@pytest.mark.parametrize("case", ["named", "direct", "using", "prefix", "wrong_id", "redirect", "empty", "denied"])
def test_origin_search_needs_first_version_and_method_claim(monkeypatch, case):
    queries, reads = [], []

    def search(q, **opts):
        queries.append(q)
        if len(queries) == 1:
            return dict(ok=True, results=[])
        return dict(ok=True, results=[{"url": "https://arxiv.org.example/abs/2101.12345"},
                                      {"url": PDF.replace("v1", "v7")}, {"url": ABS}])

    claim = {"direct": "We propose a new architecture, the DeltaNet, for maps.",
             "using": "We introduce a system based on DeltaNet.",
             "prefix": "We introduce DeltaNet-Plus, a variant."}.get(case, "We introduce a method called DeltaNet.")
    stamp = V if case != "wrong_id" else V[:-1] + "2"
    text = (f"**arXiv:{stamp}**\n[Submitted on 5 Jul 2017 (this version)]\n# Title:Survey maps\n"
            "Authors:[A Smith](https://arxiv.org/search/cs?query=Smith)\n> Abstract:" + claim)

    def read(url, **opts):
        assert opts["respect_robots"]
        reads.append(url)
        if case == "denied":
            return Page(url=url, status=451, error="robots")
        return Page(url=url, title=f"[{V}] Survey maps", status=200, markdown="" if case == "empty" else text,
                    meta={"final_url": url if case != "redirect" else url[:-1]+"2"})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research("帮我找最早提出 DeltaNet 的原始论文，最多读 1 页", rounds=3)
    assert len(queries) == 2 and reads == [ABS]
    assert d["evidence"]["assessment"]["reads"] == 1
    if case not in {"named", "direct"}:
        assert not d["ok"] and not d["evidence"]["proposals"]
        return
    point, = d["evidence"]["proposals"]
    assert point["authors"] == ["A Smith"] and point["submitted"] == "2017-07-05"
    assert text[point["start"]:point["end"]] == point["excerpt"] == claim
    assert "不能据此认定全球首发" in render_brief(d)


@pytest.mark.parametrize("q", ["DeltaNet", "DeltaNet original implementation", "original paper on DeltaNet OR Air",
                               "帮我找最早提出 DeltaNet 的原始论文，不要预印本", "site:foo.test DeltaNet 原始论文"])
def test_origin_route_does_not_take_over_general_or_qualified_queries(q):
    from wsc.search.papers import origin_topic
    assert not origin_topic(q)


@pytest.fixture
def route(monkeypatch):
    seen = []
    state = {"stamp": V, "status": 200, "mime": "application/pdf", "final": PDF, "abs": V, "found": True}

    def read(url, **kw):
        seen.append(url)
        assert kw["respect_robots"]
        if url == ABS:
            return Page(url=url, status=200, title=f"[{V}] Title", markdown="arXiv:" + state["abs"] + "\nText",
                        meta={"final_url": url})
        assert url == PDF and kw["exact_url"] and kw["engine"] == "http" and not kw["archive"]
        state["path"] = path = kw["record_warc"]
        if state["status"] == 200:
            write_response(path, url=url, status=200, headers={"Content-Type": state["mime"]},
                           body=b"%PDF-1.4\nfake\n%%EOF")
        return Page(url=url, status=state["status"], error=state.get("error", ""),
                    meta={"final_url": state["final"], "warc_recorded": True})

    def convert(path, *, find, page=None, column="full"):
        assert path.read_bytes().startswith(b"%PDF")
        if page:
            assert page == 1
            return dict(ok=True, markdown="page\narXiv:" + state["stamp"] + " [cs.CL]")
        if not state["found"]:
            return dict(ok=False, error="no_match_in_scanned_text", truncated=True)
        assert find == "Dot-Product"
        return dict(ok=True, matches=[dict(page=4, start=12, end=23, column=column)],
                    total_pages=9, markdown=find, empty_pages=[], truncated=False)

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(paper, "fetch", read)
    monkeypatch.setattr(paper, "convert_document", convert)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("no external search"))
    return state, seen


def test_natural_question(route):
    state, seen = route
    q = "帮我找 arXiv:1706.03762 的第 1 版中“Dot-Product”在哪一页？"
    d = json.loads(research(q))
    assert d["ok"] and d["query"] == q and seen == [ABS, PDF]
    assert d["rounds"][0]["fetched"] == len(d["fetched"]) == 2
    assert [x["url"] for x in d["citations"]] == seen
    assert PDF + "#page=4" in render_brief(d) and "未读取 PDF" not in render_brief(d)
    assert not state["path"].parent.exists()


def test_column_and_legacy(route):
    _, seen = route
    assert "未读取 PDF" in research(V, brief=True)
    assert seen == [ABS]
    assert "right" in research(V, brief=True, find="Dot-Product", column="right")


def test_binary_decode_is_not_the_pdf_text_layer(route):
    state, _ = route
    state["error"] = "low_quality: invalid_bytes"
    assert json.loads(research(V, find="Dot-Product"))["ok"]
    state["mime"] = "text/html"
    assert not json.loads(research(V, find="Dot-Product"))["ok"]
    state.update(mime="application/pdf", error="blocked")
    assert not json.loads(research(V, find="Dot-Product"))["ok"]


@pytest.mark.parametrize("changes", [dict(stamp=V+"0"), dict(final=PDF+"0"), dict(status=403),
                                     dict(mime="text/html"), dict(found=False)])
def test_pdf_not_verified(route, changes):
    state, _ = route
    state.update(changes)
    d = json.loads(research(V, find="Dot-Product"))
    assert not d["ok"] and len(d["citations"]) == 1 and d["failed_fetches"][0]["url"] == PDF
    assert "PDF 原句未核实" in render_brief(d) and "#page=" not in render_brief(d)
    assert not state["path"].parent.exists()


def test_unverified_abstract_stops_before_pdf(route):
    state, seen = route
    state["abs"] = V+"0"
    assert not json.loads(research(V, find="Dot-Product"))["ok"] and seen == [ABS]


@pytest.mark.parametrize("scope", [dict(limit=1), dict(track="new"), dict(recall="x"), dict(column="middle"),
                                   dict(sources=[]), dict(platform="github"), dict(target="work"), dict(schema_version=1)])
def test_incompatible_scope_no_network(route, scope):
    assert not json.loads(research(V, find="Dot-Product", **scope))["ok"]
    assert not route[1]


def test_pdf_failure_counts_once_without_promoting_abstract(route):
    state, seen = route
    state["found"] = False
    assert json.loads(research(V, find="Dot-Product", max_fetch=1))["error"] == "insufficient_read_budget"
    assert not seen
    d = json.loads(research(V, find="Dot-Product", max_fetch=2))
    assessment = d["evidence"]["assessment"]
    turn, = d["rounds"]
    assert seen == [ABS, PDF] and assessment["reads"] == turn["fetched"] == 2
    assert assessment["failed_reads"] == turn["failed"] == len(d["failed_fetches"]) == 1
    assert assessment["status"] == turn["progress"] == "unresolved"
    assert not d["ok"] and turn["cited"] == 1 and "read_failures" in d["evidence"]["gaps"]
