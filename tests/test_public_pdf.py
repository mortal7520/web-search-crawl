"""A supplied public PDF is a bounded document, never a version claim or a search."""
import hashlib
import importlib
import json

import pytest

from wsc.kernel.archive import write_response
from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.store import paper
from wsc.surfaces.mcp_search import research

URL = "https://archive.example/report.pdf?edition=3"
Q = "Find the qualification after the original sentence"
FIND = "New method"


@pytest.fixture
def source(tmp_path, monkeypatch):
    import pdf_oxide

    d = importlib.import_module("wsc.search.deep_research")
    unexpected = lambda *args, **kw: pytest.fail("no discovery or second fetch")
    monkeypatch.setattr(d, "federated_search", unexpected)
    monkeypatch.setattr(d, "fetch", unexpected)
    path = tmp_path / "sample.pdf"
    (pdf_oxide.DocumentBuilder()
        .page(600, 740).at(30, 580).text("New method in old edition.").done()
        .page(600, 740).at(30, 563).text("Left unrelated.")
        .at(330, 579).text("New method. Only below 30 percent.").done()
        .save(str(path)))
    state = dict(raw=path.read_bytes(), status=200, final=URL, mime="application/pdf", calls=[])

    def read(url, **kw):
        state["calls"].append(url)
        assert kw["respect_robots"] and kw["exact_url"] and kw["engine"] == "http"
        assert not kw["archive"] and url == URL
        if state["status"] == 200:
            write_response(kw["record_warc"], url=url, status=200, headers={"Content-Type": state["mime"]},
                           body=state["raw"])
        return Page(url=url, status=state["status"], meta={"final_url": state["final"], "warc_recorded": True})

    monkeypatch.setattr(paper, "fetch", read)
    return state


def test_single_file_one_read_with_real_page_and_column(source):
    pytest.importorskip("pypdfium2")
    supplied = URL + "#page=2"
    out = json.loads(research(Q, sources=[supplied], find=FIND, column="right", max_reads=1, limit=1))
    assert out["ok"] and source["calls"] == [URL]
    evidence, r = out["evidence"], out["research"]
    assert evidence["assessment"]["reads"] == 1 and evidence["assessment"]["supported_by"] == [URL]
    assert evidence["assessment"]["version"] == "" and not evidence["direct"]
    assert r["reads"]["inputs"][0]["url"] == supplied and r["reads"]["inputs"][0]["citation"] == 1
    assert r["reads"]["attempts"][0]["remaining_total"] == 0
    assert r["state"] == "candidate" and r["entailment"] == "unverified_without_model"
    hit, = r["anchors"]
    loc = hit["locator"]
    assert hit["excerpt"] == out["fetched"][0]["markdown"][hit["start"]:hit["end"]]
    assert not any(x in hit["excerpt"] for x in ("old edition", "Left unrelated", "<!-- Page"))
    assert "Only below 30 percent." in hit["excerpt"]
    assert loc["page"] == 2 and loc["column"] == "right"
    assert loc["file_sha256"] == hashlib.sha256(source["raw"]).hexdigest()
    assert hit["excerpt"][loc["match_start"]-loc["start"]:loc["match_end"]-loc["start"]] == FIND
    brief = render_brief(out)
    assert supplied in brief and "指定版本" not in brief and "第 2 页" in brief


@pytest.mark.parametrize("url", ["http://localhost/x.pdf", "file:///archive.pdf", URL+"#page=0",
                                  URL+"#page=1&other", URL+"#secret", "https://archive.example/report",
                                  "https://arxiv.org/pdf/1706.03762v1.pdf", URL.replace("://","://x:y@")])
def test_invalid_source_is_not_a_search_or_an_unpinned_version(source, url):
    out = json.loads(research(Q, sources=[url], find=FIND))
    assert not out["ok"] and not source["calls"]


def test_respects_exhausted_and_conflicting_modes(source):
    for kw in (dict(max_reads=0), dict(max_fetch=0), dict(limit=0), dict(track="new"), dict(recall="old"),
               dict(sources=[URL, URL]), dict(target="story"), dict(platform="github"), dict(column="side")):
        assert not json.loads(research(Q, find=FIND, **{"sources": [URL], **kw}))["ok"]
    assert not source["calls"]


@pytest.mark.parametrize("changes", [dict(final=URL+"x"), dict(mime="text/html"), dict(status=451),
                                      dict(raw=b"garbage")])
def test_unreadable_pdf_costs_one_read_and_cannot_become_a_quote(source, changes):
    source.update(changes)
    out = json.loads(research(Q, sources=[URL], find=FIND, max_reads=1))
    assert not out["ok"] and source["calls"] == [URL]
    assert not out["research"]["anchors"] and not out["citations"]
    assert out["research"]["reads"]["inputs"][0]["state"] == "failed"
