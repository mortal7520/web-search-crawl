"""Actual hosted stepping. Every new interpretation retains both spans and its limits."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.surfaces.mcp_search import research_start, research_step

dr = importlib.import_module("wsc.search.deep_research")
TOPIC = "reservoir buffer"
LEFT = "The reservoir buffer holds excess rain. Control depends on a working gauge."
RIGHT = "A packet buffer absorbs sudden bursts. Delay grows when its drain rate is too low."
A, B, C = ("https://water.example/r", "https://queue.example/q", "https://mirror.example/copy")


@pytest.fixture
def material(monkeypatch):
    texts = {A: LEFT, B: RIGHT, C: LEFT}
    reads = []

    def read(url, **kwargs):
        reads.append(url)
        assert kwargs["respect_robots"] and kwargs["exact_url"]
        return Page(url=url, status=200, markdown=texts[url], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("closed scope performed a search"))
    return reads


def step(m, value=None):
    return json.loads(research_step(m["research_id"], m["continuation"], value))


def session(purpose, *, conflict=False):
    m = step(json.loads(research_start(TOPIC, purpose=purpose, sources=[A, B], needs=["buffer"])))
    for n, body in enumerate((LEFT, RIGHT)):
        assert m["request"]["method"] == "extract_claims"
        spans = m["request"]["arguments"]["artifact_chunk"]["anchors"]
        claims = []
        for i, text in enumerate(body[:-1].split(". ")):
            quote = text + "."
            key = next(s["anchor_id"] for s in spans if quote in s["excerpt"])
            claims.append(dict(quote=quote, anchor_id=key, statement="Same hypothesis" if conflict and not i else quote,
                               relation="limits" if i else "contradicts" if conflict and n else "supports",
                               inferred=False))
        m = step(m, claims)
    assert m["request"]["method"] == "synthesize_delta"
    reviews = [dict(claim_id=f"C{i}", applies=True, entailment="supported",
                    reason="This sentence states the constraint directly.") for i in range(1, 5)]
    return m, reviews


@pytest.mark.parametrize("scope", ["conflicted", "different_version", "different_context", "scope_unresolved"])
def test_challenge_is_not_automatically_a_contradiction(material, scope):
    m, reviews = session("counterexample", conflict=True)
    reviews[2].update(entailment="contradicted", applies=scope == "conflicted")
    if scope in {"different_version", "different_context"}:
        reviews[2]["mismatch"] = scope
    result = step(m, dict(reviews=reviews, findings=[]))["result"]
    r = result["research"]
    assert r["contrasts"] == [dict(support="C1", challenge="C3", state=scope)]
    assert (r["state"] == "conflicted") == (scope == "conflicted")
    assert not r["findings"] and "C1 ↔ C3" in render_brief(result)


@pytest.mark.parametrize("kind,mode", [("transfer", "transfer"), ("combination", "compare"),
                                       ("bridge", "discover")])
@pytest.mark.parametrize("case", ["accepted", "unbound", "missing", "inapplicable", "bad_shape", "same"])
def test_two_ends_are_required_for_interpretation(material, kind, mode, case):
    m, reviews = session(mode)
    link = dict(kind=kind, shared="buffer", requires="C2", boundary="C4",
                risk="Verify drain capacity before accepting additional bursts.")
    if kind == "bridge":
        link.update(requires="", boundary="")
    if case == "inapplicable":
        reviews[2].update(applies=False, mismatch="different_context")
    elif case == "unbound":
        link["boundary"] = "C0"
    elif case == "missing":
        if kind == "bridge":
            link["shared"] = "reservoir"
        else:
            link["requires"] = ""
    elif case == "bad_shape":
        link["risk"] = " "
    elif case == "same":
        if kind == "bridge":
            link["shared"] = "uff"
        else:
            link["boundary"] = "C2"
    change = dict(kind="independent_delta", main="C1", additional="C3", before="Only measure storage volume.",
                  changes_decision="Monitor both storage and drain capacity.", connection=link,
                  independence="One engineering guide describes spill control, the other network measurements.")
    result = step(m, dict(reviews=reviews, findings=[change]))["result"]
    assert len(material) == 2
    assert bool(result["research"]["findings"]) == (case == "accepted")
    if case == "accepted":
        assert link["risk"] in render_brief(result)
        assert result["research"]["independence"] == "unverified"


def test_comparison_is_per_distinct_extract_and_leaves_semantics_open(material):
    needed = ["rain", "packet", "electricity"]
    d = dr.deep_research(TOPIC, purpose="compare", sources=[A, B, C], needs=needed)
    r = d["research"]
    assert [row["term"] for row in r["matrix"]] == needed
    assert [cell["citations"] for cell in r["matrix"][0]["cells"]] == [[1, 3], [2]]
    assert [[cell["state"] for cell in row["cells"]] for row in r["matrix"]] == [
        ["located", "missing"], ["missing", "located"], ["missing", "missing"]]
    assert r["entailment"] == "unverified_without_model" and not r["findings"] and not r["claims"]
    assert "[1,3] 找到" in render_brief(d)
    assert dr.deep_research(TOPIC, purpose="locate", sources=[A, B], needs=needed)["research"]["matrix"] == []


@pytest.mark.parametrize("case", ["different", "late_copy", "common_bibliography", "too_long", "many_refs"])
def test_check_actual_texts_after_short_alignment_window(monkeypatch, case):
    paragraphs = " ".join("field"+str(i) for i in range(2300))
    extra = " ".join("slot"+str(i+4000) for i in range(2300))
    if case == "late_copy":
        common = "One precise reading after independent observations was reported in the meeting."
        paragraphs += " " + common
        extra += " XXX " + common.upper()
    if case == "common_bibliography":
        paragraphs += " doi:10.8765/old"
        extra += " https://doi.org/10.8765/OLD"
    if case == "too_long":
        extra += "y" * 96000
    if case == "many_refs":
        extra += " ".join(f" doi:10.8765/q{k}" for k in range(98))
    pages = {A: LEFT+"\n\n"+paragraphs, B: RIGHT+"\n\n"+extra}
    monkeypatch.setattr(dr, "fetch", lambda url, **k: Page(url=url, status=200, markdown=pages[url],
                                                           meta={"final_url": url}))
    msg, reviews = session("transfer")
    connection = dict(kind="transfer", shared="Buffer control", requires="C2", boundary="C4",
                      risk="Capacity does not determine the service rate.")
    change = dict(kind="independent_delta", main="C1", additional="C3", before="Increase storage",
                  changes_decision="Measure drainage before adding capacity", independence="Different instruments",
                  connection=connection)
    data = step(msg, dict(reviews=reviews, findings=[change]))["result"]
    assert data["evidence"]["source_comparison"]["partial"]
    assert bool(data["research"]["findings"]) == (case == "different")
    assert data["research"]["independence"] == "unverified"


@pytest.mark.parametrize("start", range(16))
def test_full_pair_does_not_miss_a_matching_run_between_windows(start):
    from wsc.search.comparison import compare_full_pair
    shared = "abcdefghijklmnopqrstuvwx0123456789ABCDEFGHIJKLMN"
    assert len(shared) == 48
    a = "h" * start + " ".join(shared)
    b = "g" * (3001 + 2 * start) + shared.swapcase()
    assert compare_full_pair(a, b) == compare_full_pair(b, a) == "text_overlap"
