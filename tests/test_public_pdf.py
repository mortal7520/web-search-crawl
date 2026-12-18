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


def _respond(monkeypatch, raw, selections):
    from unittest.mock import MagicMock
    from wsc.store.pdf_passage import locate
    from wsc.surfaces import research as surface
    from wsc.surfaces.mcp_search import research_start, research_step

    def reader(version, term, column, **opts):
        sheet = MagicMock()
        sheet.get_textpage.return_value.get_text_bounded.return_value = raw
        result = locate([sheet], term, 1, column)
        return dict(**result, excerpt=result["markdown"], sha256="a" * 64, url=URL,
                    status=200, file_verified=True)

    monkeypatch.setattr(surface, "_read_paper", reader)

    def step(m, value=None):
        return json.loads(research_step(m["research_id"], m["continuation"], value))

    m = step(json.loads(research_start(Q, sources=[URL], find=FIND)))
    spans = m["request"]["arguments"]["artifact_chunk"]["anchors"]
    proposals = [dict(quote=q, statement="The selected sentence was observed.", relation="supports",
                      anchor_id=spans[i]["anchor_id"], inferred=False) for i, q in selections]
    m = step(m, proposals)
    if not m["done"]:
        reviews = [dict(claim_id=c["claim_id"], applies=True, entailment="supported", reason="Literal quote.")
                   for c in m["request"]["arguments"]["verified_graph"]["proposals"]]
        finding = dict(kind="original_detail", main="C1", additional="C2", independence="",
                       before="Apply everywhere.", changes_decision="Check the actual limit first.")
        m = step(m, dict(reviews=reviews, findings=[finding] if len(reviews) == 2 else []))
    return m["result"]


@pytest.mark.parametrize("marker", ["\x02", "\u00ad"])
@pytest.mark.parametrize("copied", [False, True])
def test_pdf_discretionary_break_has_raw_and_reading_coordinates(monkeypatch, marker, copied):
    quote = f"The ex{marker}ception is water."
    raw = f"Before bre{marker}aks. New method. {quote}"
    clear = "The exception is water."
    out = _respond(monkeypatch, raw, [(0, "New method."), (0, quote if copied else clear)])
    first, second = out["research"]["claims"]
    assert len(out["research"]["findings"]) == 1
    assert second["reading_text"] == clear and clear in render_brief(out)
    marked = next(line for line in render_brief(out).splitlines() if f"【{clear}】" in line)
    assert second["anchor_id"] in marked and "New method." in marked
    for claim in (first, second):
        loc = claim["locator"]
        assert raw[loc["start"]:loc["end"]] == claim["quote"]
        assert out["fetched"][0]["markdown"][claim["start"]:claim["end"]] == claim["quote"]
    assert second["quote"] == quote


@pytest.mark.parametrize(("body", "quote"), [
    ("water", "wa\x02ter"), ("wa-ter", "water"), ("wa\x02ter water", "water"),
    ("3\x020", "30"), ("wa\x03ter", "water"), ("wa ter", "water")])
def test_pdf_no_guessing_at_marks_or_ambiguous_letters(monkeypatch, body, quote):
    from wsc.search.cognition import valid

    result = _respond(monkeypatch, "New method. " + body, [(0, quote)])
    assert not result["research"]["claims"] and not result["research"]["findings"]
    assert not valid("extract_claims", [dict(anchor_id="A1", quote="wa\x02ter", statement="water",
                                             relation="supports", inferred=False)])


def test_two_overlapping_pdf_windows_are_not_two_physical_passages(monkeypatch):
    raw = "New method. The sample needs water. New method."
    out = _respond(monkeypatch, raw, [(0, "The sample needs water."), (1, "needs water.")])
    assert len(out["research"]["claims"]) == 2 and not out["research"]["findings"]
