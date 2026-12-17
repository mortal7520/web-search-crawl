"""Compare retrieved texts without votes, silent expansion, or erased revisions."""
import importlib
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from wsc.fetch import http, router
from wsc.kernel.models import Page
from wsc.search.comparison import compare_sources
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")


def test_shared_work_mentions_do_not_merge_editions_or_count_repeated_text():
    a = "One doi:10.1234/ABC arXiv:2303.01234v1 RFC 80 section 2.4"
    b = "Two https://doi.org/10.1234/abc arXiv:2303.01234v2 RFC 80 section 2.40"
    refs = compare_sources([dict(markdown=s) for s in (a, a, b)], [])["shared_references"]
    assert [r["identifier"] for r in refs] == ["doi 10.1234/abc"]
    assert [p["citation"] for p in refs[0]["mentions"]] == [1, 3]
    for p in refs[0]["mentions"]:
        assert (a, a, b)[p["citation"]-1][p["start"]:p["end"]] == p["excerpt"]


@pytest.mark.parametrize("mode", ["ok", "wrong", "denied", "redirected"])
def test_two_accounts_refer_to_same_normative_section(monkeypatch, mode):
    root = "https://www.rfc-editor.org/rfc/rfc4321"
    a, b = "https://reports.example.org/a", "https://other.example.org/b"
    hits = [dict(url=u, source="demo") for u in (a, b, root+".pdf")]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=hits))
    paragraph = "   Readers SHOULD NOT assume the default unless explicitly permitted."
    text = "Request for Comments: " + ("1234" if mode == "wrong" else "4321")
    text += "\n\n3.2.  Limits\n\n" + paragraph + "\n\n3.3.  More\n\nOther."

    def read(url, **opts):
        assert opts["respect_robots"]
        if url == root+".txt" and mode == "denied":
            return Page(url=url, status=451, error="robots")
        body = {a: "See RFC 4321 section 3.2 for defaults.",
                b: f"Check the [defaults]({root}#section-3.2-1).", root+".txt": text}[url]
        final = root+".html" if mode == "redirected" and url == root+".txt" else url
        return Page(url=url, markdown=body, status=200, meta={"final_url":final})

    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research("defaults RFC 4321", rounds=1, max_fetch=3)
    row, = result["evidence"]["source_comparison"]["shared_references"]
    assert result["evidence"]["assessment"]["reads"] == 3
    assert row["identifier"] == "RFC 4321 3.2"
    report = result["research"]
    reference, = [r for r in report["relations"] if r["kind"] == "shared_reference"]
    anchors = {a["anchor_id"]: a for a in report["anchors"]}
    assert {result["citations"][i-1]["url"] for i in reference["citations"]} == {a, b}
    assert [anchors[k]["excerpt"] for k in reference["anchors"]] == [p["excerpt"] for p in row["mentions"]]
    assert not report["findings"]
    if mode != "ok":
        assert "source" not in row
        assert "source" not in reference and "qualification" not in reference
        return
    note = row["qualification"]
    assert text[note["start"]:note["end"]] == paragraph == note["excerpt"]
    assert result["citations"][row["source"]["citation"]-1]["url"] == root+".txt"
    assert anchors[reference["source"]]["citation"] == row["source"]["citation"]
    assert anchors[reference["qualification"]]["excerpt"] == paragraph


def test_edition_route_leaves_explicit_formats_domains_and_mixed_ids_untouched():
    from wsc.search.standards import text_edition
    rows = [{"url": "https://www.rfc-editor.org/rfc/rfc1234.pdf"}]
    for q in ("RFC 1234 PDF", "RFC 1234 RFC 4321", "site:other.test RFC 1234", "RFC 4321"):
        assert text_edition(q, rows) is rows
    fake = [{"url": "https://www.rfc-editor.org.example/rfc/rfc1234.html"}]
    assert text_edition("RFC 1234", fake) is fake


BASE = "https://reports.example.org/"
SOURCES = [BASE + "a", "https://other.example.org/b", BASE + "c"]
BODY = ("首次调查覆盖多个片区。记录来自港口的人工巡查和车辆通行计数。"
        "所有站点都在同一时段校准设备，去掉重复记录，复核员随后重新计算了各片区的分布。"
        "东岸共计 120 辆车通过，西岸情况尚不清楚。")


def test_real_search_path_keeps_revisions_and_offsets(monkeypatch):
    texts = [BODY, BODY, BODY.replace("120", "12")]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw:
                        dict(ok=True, results=[dict(url=u, snippet="same") for u in SOURCES]))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=texts[SOURCES.index(u)]))
    data = json.loads(research("东岸", rounds=1))
    assert [c["url"] for c in data["citations"]] == SOURCES
    result = data["evidence"]["source_comparison"]
    assert [g["citations"] for g in result["groups"]] == [[1, 2], [3]]
    pair, = result["overlaps"]
    assert pair["citations"] == [1, 3] and result["independence"] == "unverified"
    report = data["research"]
    assert report["distinct_texts"] == 2 and report["independence"] == "unverified"
    same, change = report["relations"]
    assert same == dict(kind="same_text", citations=[1, 2])
    assert change["kind"] == "text_overlap" and change["citations"] == [1, 3]
    for ref, text in zip(change["difference"], (texts[0], texts[2]), strict=True):
        point = next(a for a in report["anchors"] if a["anchor_id"] == ref)
        assert text[point["start"]:point["end"]] == point["excerpt"]
    for i, (a, b), term in zip([0, 2], pair["difference"], ["120", "12"], strict=True):
        assert texts[i][a:b] == term
    view = research("东岸", rounds=1, brief=True)
    assert "提取文本完全相同" in view and "上下文" in view
    for (a, b), ctx, term in zip(pair["difference"], pair["contexts"], ["120", "12"], strict=True):
        assert ctx["value"] == term and f"差异 {a}–{b}  {term}" in view
        assert f"上下文 {ctx['start']}–{ctx['end']}" in view
    assert "evidence" not in json.loads(research("东岸", schema_version=1))


def test_full_text_not_preview_and_limited_alignment():
    shared = "这一段只是共同的网页模板。" * 600
    result = compare_sources([dict(markdown=shared + str(i)) for i in range(10)], [])
    assert len(result["groups"]) == 10 and result["partial"] == list(range(1, 9))
    assert result["not_aligned"] == [9, 10]
    assert not any("difference" in p for p in result["overlaps"])


def test_recurring_words_still_align_after_a_different_first_character():
    body = "早间值班人员记录所有班次客流数量并在结束后提交汇总。" * 15
    pair, = compare_sources([dict(markdown=c + body) for c in "甲乙"], [])["overlaps"]
    assert pair["shared"] == [(1, 391), (1, 391)]
    assert "difference" not in pair


def test_late_version_change_beats_link_churn():
    line = "Updated in release 4.2.1: The exported table now contains one entry per station, including those with no data."
    base = "[manual](https://docs.example.org/4.2/source)\n" + ("method " * 2000) + "\n" + line
    repeated = "Updated in release 4.1: The table includes every station, including those with no data."
    base += "\n" + repeated
    newer = base.replace("4.2.1:", "4.3:").replace("4.2/source", "4.3/source")
    result = compare_sources([dict(markdown=base), dict(markdown=newer)], ["station", "entry"])
    pair, = result["overlaps"]
    assert result["partial"] == [1, 2]
    assert all(a > 6000 for a, _ in pair["difference"])
    assert "4.2.1" in pair["contexts"][0]["excerpt"] and "4.3" in pair["contexts"][1]["excerpt"]
    # If multiple differing rows share the frame, don't guess a pairing.
    ambiguous = newer.replace("4.1:", "4.0:")
    result = compare_sources([dict(markdown=base), dict(markdown=ambiguous)], ["station", "entry"])
    assert not any("difference" in p for p in result["overlaps"])


def test_different_length_repeated_statements_and_empty_span():
    from wsc.search.brief import _comparison_lines
    line = "Updated in release 4.3: The export includes every submitted entry from the public catalogue of published names."
    edited = line.replace("includes every", "includes nearly every")
    prefix = "contents " * 360 + "\n"
    for first, second in [(line, prefix+edited), (prefix+line+"\n"+line, prefix+line+"\n"+edited)]:
        result = compare_sources([dict(markdown=first), dict(markdown=second)], ["Export"])
        assert 2 in result["partial"]
        pair, = result["overlaps"]
        assert [ctx["value"] for ctx in pair["contexts"]] == ["", "nearly"]
        assert "此处无对应文字" in "\n".join(_comparison_lines(result))


def test_terms_survive_distinct_sources_and_repeated_excerpts():
    from wsc.search.brief import _comparison_lines
    pages = [dict(markdown="Salt")]*8 + [dict(markdown="Water")]
    result = compare_sources(pages, ["SALT", "Salt"])
    assert result["query_strings"] == [{"terms": ["salt"], "citations": list(range(1, 9))}]
    assert "检索字串「salt」" in "\n".join(_comparison_lines(result))


def test_sensitive_context_and_short_matching_headlines():
    texts = [dict(markdown=BODY + " Bearer " + "a"*16),
             dict(markdown=BODY.replace("120", "22")), dict(markdown=BODY[:11])]
    pair, = compare_sources(texts, [])["overlaps"]
    assert pair["contexts"][0] is None and pair["contexts"][1]["excerpt"]
    assert compare_sources(texts, ["东岸", "西岸"])["query_strings"] == [
        {"terms": ["东岸", "西岸"], "citations": [1, 2]}]


def test_source_pool_is_closed_even_for_empty_or_conflicting_requests(monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("search escaped source pool"))
    calls = []

    def read(url, **kw):
        calls.append(url)
        assert kw["engine"] == "http" and kw["respect_robots"] and kw["exact_url"]
        return Page(url=url, status=200 if url == SOURCES[0] else 451, markdown=BODY, meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    for bad in ([], [BASE]*9, [BASE,"file:///no"], ["http://127.0.0.1"], [BASE+"?token=dummy"]):
        assert not json.loads(research("test", sources=bad))["ok"]
    for question in ("site:reports.example.org test", "arXiv:1706.03762v1"):
        assert not json.loads(research(question, sources=SOURCES))["ok"]
    assert not dr.deep_research("topic", sources=SOURCES, max_fetch=0)["ok"]
    assert not calls
    result = json.loads(research("test", sources=SOURCES, limit=2, rounds=3))
    assert sorted(calls) == sorted(SOURCES[:2]) and len(result["rounds"]) == 1
    assert len(result["citations"]) == len(result["failed_fetches"]) == 1
    assert "insufficient_comparable_sources" in result["evidence"]["gaps"]
    assert result["evidence"]["unread"] == [SOURCES[2]]
    assert not json.loads(research("test", sources=SOURCES[1:]))["ok"]


@pytest.mark.parametrize("mode", ["redirect", "transport_error", "robots", "alternate"])
def test_exact_read_does_not_open_other_locations(monkeypatch, mode):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        assert not kwargs["allow_redirects"]
        if mode == "transport_error":
            raise OSError
        return SimpleNamespace(status_code=302 if mode == "redirect" else 200, close=lambda: None,
                               headers={"Location": BASE+"other", "Content-Type": "text/html",
                                        "Link": '<next.md>; rel="alternate"; type="text/markdown"', "Vary": "RSC"},
                               iter_content=lambda: [b"<p>__next_f</p>"])

    def fail(*a, **kw):
        pytest.fail("unexpected cache or alternate fetch")

    for module in [http, router]:
        monkeypatch.setattr(module, "validate_public_url", lambda u, **kwargs: (u, []))
    monkeypatch.setattr(http, "_apply_dns_pin", lambda *a: None)
    monkeypatch.setattr(router, "check_robots_txt", lambda *a: {"allowed": mode != "robots"})
    monkeypatch.setattr(http, "_H2_POOL", SimpleNamespace(
        borrow=lambda **kw: nullcontext((SimpleNamespace(get=get), lambda: None))))
    for name in ["fetch_wreq", "fetch_rsc_flight", "cached_http_get", "find_alternate_markdown_url"]:
        monkeypatch.setattr(http, name, fail)
    p = router.fetch(BASE, engine="http", exact_url=True, respect_robots=True, archive=False)
    assert calls == ([] if mode == "robots" else [BASE])
    assert (not p.error) == (mode == "alternate")
    assert not router.fetch(BASE, exact_url=True).ok()


@pytest.mark.parametrize("case", ["identifier", "siblings", "distinct"])
def test_mirror_cannot_be_a_second_independent_observer_of_the_same_publication(monkeypatch, case):
    from wsc.surfaces.mcp_search import research_start, research_step

    urls = ["https://journal.example/field", "https://mirror.invalid/field", "https://daily.example/story"]
    body = ["Quartz calibration A was accepted. doi:10.1234/alpha"] * 2
    body += ["Version B for cold weather needs testing. doi:10.1234/alpha"]
    if case != "identifier":
        body = [t.split(" doi:")[0] for t in body]
    if case == "siblings":
        urls[0] = "https://east.journal.example/field"
        urls[2] = "https://west.journal.example/story"
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, markdown=body[urls.index(u)], status=200,
                                                           meta={"final_url": u}))
    msg = json.loads(research_start("Quartz calibration testing", sources=urls, purpose="compare"))
    def step(d, proposal=None):
        return json.loads(research_step(d["research_id"], d["continuation"], proposal))
    msg = step(msg)
    for i in range(3):
        excerpt = msg["request"]["arguments"]["artifact_chunk"]["anchors"][0]
        assert excerpt["citation"] == i + 1
        claim = dict(quote=excerpt["excerpt"], statement=excerpt["excerpt"], relation="supports",
                     anchor_id=excerpt["anchor_id"], inferred=False)
        msg = step(msg, [claim] if i else [])
    snapshot = msg["request"]["arguments"]["verified_graph"]
    assert snapshot["independence"] == "unverified"
    expected = ["same_text", "shared_reference"] if case == "identifier" else ["same_text"]
    assert [row["kind"] for row in snapshot["relations"]] == expected
    if case == "identifier":
        assert snapshot["relations"][1]["citations"] == [1, 3]
    reviews = [dict(claim_id=f"C{i}", entailment="supported", applies=True, reason="Mentions procedure.")
               for i in (1, 2)]
    finding = dict(kind="independent_delta", main="C1", additional="C2", before="Choose A",
                   changes_decision="Run a second study before choosing B", independence="Separate titles")
    r = step(msg, dict(reviews=reviews, findings=[finding]))["result"]["research"]
    assert bool(r["findings"]) == (case == "distinct")
    assert r["rejected_proposals"] == int(case != "distinct")
