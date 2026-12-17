"""V2: trust the document coordinates, independently assess claims and decisions."""
from __future__ import annotations

import importlib
from hashlib import sha256

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.cognition import Cognition, SHAPES, UNVERIFIED
from wsc.surfaces.research import cli_cognition, research_result

dr = importlib.import_module("wsc.search.deep_research")
QUERY = "RFC 1234 §2.1 deployment"
URL = "https://www.rfc-editor.org/rfc/rfc1234.txt"
SUPPORTED = "Docker is supported."
LIMIT = "Windows clients need a separate driver."
DOC = ("Network Working Group\nRequest for Comments: 1234    Publisher\n" + "Preface\n" * 910 +
       f"2.1.  Deployment\n\n   {SUPPORTED}\n\n   {LIMIT}\n\n2.2.  Next\n\n   Unrelated.")


@pytest.fixture
def calls(monkeypatch):
    log = []

    def read(url, **opts):
        assert opts["respect_robots"] is True and opts["exact_url"] is True
        log.append(url)
        return Page(url=url, status=200, engine="http", markdown=DOC, meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    return log


def proposal(quote, statement=None, **opts):
    values = dict(quote=quote, statement=statement or quote, anchor_id="A1", relation="supports", inferred=False)
    return {**values, **opts}


def review(i, support="supported", applies=True):
    return dict(claim_id=f"C{i}", entailment=support, reason="The passage explicitly states this.",
                applies=applies)


def detail(**opts):
    return {**dict(kind="original_detail", main="C1", additional="C2", before="Install Docker alone.",
                   changes_decision="Also acquire the driver for Windows clients.", independence=""), **opts}


def run(claims, reviews, findings=(), **opts):
    runner = research_result(QUERY, cognition=Cognition(hosted=True), **opts)
    first = next(runner)
    assert first["method"] == "compile_intent"
    first["expected"].clear()
    assert SHAPES["compile_intent"]
    step = runner.send({"purpose": "investigate", "needs": ["deployment"]})
    assert step["method"] == "extract_claims"
    # The transport holds only a copy. Changing it cannot rewrite the anchor.
    step["arguments"]["artifact_chunk"]["anchors"][0]["excerpt"] = "forged"
    step = runner.send(claims)
    assert step["method"] == "synthesize_delta"
    step["arguments"]["verified_graph"]["proposals"][0]["quote"] = "forged"
    with pytest.raises(StopIteration) as finished:
        runner.send(dict(reviews=reviews, findings=list(findings)))
    return finished.value.value


def test_tier_zero_only_confirms_source_and_exact_offsets(calls):
    result = research_result(QUERY)
    assert calls == [URL] and SUPPORTED not in result["fetched"][0]["markdown"]
    r = result["research"]
    assert r["state"] == "candidate" and r["entailment"] == UNVERIFIED
    assert r["cognition"]["tiers"] == ["tier0"] and not r["cognition"]["calls"]
    assert not r["claims"] and not r["findings"]
    anchor, = r["anchors"]
    assert anchor["start"] > 6000 and anchor["excerpt"] == DOC[anchor["start"]:anchor["end"]]
    assert r["artifacts"][0]["text_sha256"] == sha256(DOC.encode()).hexdigest()
    assert "语义支持未核实" in render_brief(result)


def test_no_self_verification_or_out_of_span_quotes(calls):
    r = run([proposal(SUPPORTED, "Docker is required."), proposal("Unrelated."),
             proposal("forged"), proposal(SUPPORTED, anchor_id="A2"), proposal("Docker", inferred=True)],
            [review(1), review(2), review(3)], [detail()], purpose="locate")["research"]
    assert r["task"]["purpose"] == "locate"
    assert r["state"] == "candidate" and not r["findings"]
    assert r["claims"][0]["quote"] == SUPPORTED
    assert r["claims"][0]["judged_by"] == "host" and r["claims"][1]["inferred"]
    assert r["rejected_proposals"] == 5 and len(r["claims"]) == 2


@pytest.mark.parametrize("supported,applies", [("unknown", True), ("supported", False), ("contradicted", True)])
def test_pinned_original_alone_does_not_prove_a_claim(calls, supported, applies):
    r = run([proposal(SUPPORTED)], [review(1, supported, applies)])["research"]
    assert r["state"] == "candidate" and r["claims"][0]["anchor_verified"]


def test_anchored_detail_requires_change_of_decision(calls):
    result = run([proposal(SUPPORTED), proposal(LIMIT, relation="limits")], [review(1), review(2)],
                 [detail(), detail(changes_decision="Install Docker alone."), detail(additional="C1"),
                  detail(kind="independent_delta", independence="Other paragraph.")])
    r = result["research"]
    assert r["findings"] == [detail()] and r["state"] == "verified_primary"
    assert r["rejected_proposals"] == 3 and calls == [URL]
    for claim in r["claims"]:
        assert DOC[claim["start"]:claim["end"]] == claim["quote"]
    assert "原文深挖" in render_brief(result) and detail()["changes_decision"] in render_brief(result)


def test_contradictions_and_ambiguous_reviews(calls):
    r = run([proposal(SUPPORTED), proposal(LIMIT, SUPPORTED, relation="contradicts")],
            [review(1), review(2, "contradicted")], [detail()])["research"]
    assert [c["conflicts"] for c in r["claims"]] == [["C2"], ["C1"]]
    assert not r["findings"] and r["state"] == "conflicted"
    r = run([proposal(SUPPORTED)], [review(1), review(1, "contradicted")])["research"]
    assert r["entailment"] == UNVERIFIED and r["claims"][0]["state"] == "candidate"


def test_cognitive_fallback_does_not_repeat_failures_or_log_material(calls):
    class Unavailable:
        def compile_intent(self, raw_query, context):
            raise TimeoutError("private details")

    class Local:
        def compile_intent(self, raw_query, context):
            context["sites"].append("malicious.example")
            return dict(purpose="locate", needs=[])

        def extract_claims(self, spec, artifact_chunk):
            return [{"arbitrary": "unexpected"}]

    cog = Cognition((("api", Unavailable()), ("local", Local())))
    result = research_result(QUERY, cognition=cog)
    r = result["research"]
    assert r["task"]["sites"] == [] and calls == [URL]
    assert r["cognition"]["tiers"] == ["local", "tier0"]
    assert r["cognition"]["calls"] == 3 and r["entailment"] == UNVERIFIED
    assert "private details" not in str(result) and "unexpected" not in str(result)


def test_no_implicit_llm_api_or_automatic_sidecar(monkeypatch, calls):
    monkeypatch.delenv("WSC_RESEARCH_LOCAL", raising=False)
    monkeypatch.setenv("WSC_RESEARCH_API_BASE", "https://outside.example:443")
    monkeypatch.setenv("WSC_RESEARCH_API_MODEL", "example")
    monkeypatch.delenv("WSC_RESEARCH_API_CALLS", raising=False)
    assert not cli_cognition("auto").providers
    monkeypatch.setenv("WSC_RESEARCH_API_CALLS", "1")
    assert not cli_cognition("off").providers
    r = research_result(QUERY, cognition=cli_cognition("auto"))["research"]
    assert r["cognition"]["calls"] == 1
    assert r["cognition"]["tiers"] == ["tier0"] and calls == [URL]


def test_no_paid_calls_on_empty_or_bad_scope(calls):
    cog = Cognition(hosted=True)
    for kw in ({"max_reads": -1}, {"max_reads": False}, {"sources": ["http://127.0.0.1/"]},
               {"purpose": "browse_anything"}, {"schema_version": 1, "max_reads": 6}):
        assert research_result(QUERY, cognition=cog, **kw)["ok"] is False
    assert not calls and not cog.calls and not cog.log

def test_render_does_not_hide_contradiction_or_uncertainty(calls):
    result = run([proposal(SUPPORTED, inferred=True)], [review(1, "contradicted", False)])
    brief = render_brief(result)
    assert all(s in brief for s in ("反驳", "推断", "适用条件待核", "候选"))


def test_host_cannot_supply_its_own_validation_state(calls):
    runner = research_result(QUERY, cognition=Cognition(hosted=True))
    next(runner)
    runner.send(None)
    with pytest.raises(StopIteration) as finished:
        runner.send([proposal(SUPPORTED, state="verified_primary", judged_by="host")])
    r = finished.value.value["research"]
    assert not r["claims"] and r["state"] == "candidate"
    assert r["entailment"] == UNVERIFIED


@pytest.mark.parametrize("judgment,expected", [("supported", "observed_secondary"),
                                                ("unknown", "candidate"), ("contradicted", "candidate")])
def test_secondary_reports_need_positive_support(monkeypatch, judgment, expected):
    urls = ["https://report.example/notice", "https://upstream.example/statement"]

    def read(url, **kwargs):
        return Page(url=url, title="Docker", status=200, markdown=SUPPORTED,
                    html=f'<html><head><meta name="dc.source" content="{urls[1]}"></head></html>' if url == urls[0] else "",
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    runner = research_result("Docker", sources=urls, cognition=Cognition(hosted=True))
    next(runner)
    runner.send(None)
    runner.send([proposal(SUPPORTED)])
    runner.send([])
    with pytest.raises(StopIteration) as finished:
        runner.send({"reviews": [review(1, judgment)], "findings": []})
    r = finished.value.value["research"]
    assert r["claims"][0]["origin"] == "secondary" and r["state"] == expected
