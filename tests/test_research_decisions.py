"""Read feedback is local, soft, and subordinate to actual user constraints."""
import importlib

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief

dr = importlib.import_module("wsc.search.deep_research")
A = "https://docs.example.net/first"
B = "https://docs.example.net/second"
C = "https://manual.example.org/same"


@pytest.fixture
def results(monkeypatch):
    state = dict(status=503, pages=[A, B, C], reports={}, calls=[], searches=[])

    def discover(q, **kw):
        state["searches"].append(q)
        return dict(ok=True, source_reports=state["reports"], results=[
            dict(url=u, title="Copper Print public manual", source="index") for u in state["pages"]
        ])

    def read(u, **kw):
        assert kw["respect_robots"]
        state["calls"].append(u)
        status = state["status"] if u == A else 200
        return Page(url=u, status=status, markdown="Copper Print explains proofs on press." if status == 200 else "",
                    meta={"final_url": u})

    monkeypatch.setattr(dr, "federated_search", discover)
    monkeypatch.setattr(dr, "fetch", read)
    return state


@pytest.mark.parametrize("status,expected", [(200, B), (404, B), (403, B), (429, C), (503, C)])
def test_failed_host_costs_a_slot_but_not_the_last_chance(results, status, expected):
    results["status"] = status
    d = dr.deep_research("Copper Print", max_reads=2, rounds=1)
    assert results["calls"] == [A, expected]
    reads = d["research"]["reads"]["attempts"]
    assert [r["remaining_total"] for r in reads] == [1, 0]
    if expected == C:
        assert reads[0]["state"] == "failed"
        assert reads[1]["reason"] == "read_feedback" and reads[1]["after_failure"] == 1
        assert d["research"]["frontier"]["pending"] == 1
        assert d["citations"][0]["url"] == C


def test_feedback_never_widens_user_scope_or_persists(results):
    for opts in [dict(sources=[A, B, C]), dict(target="Copper Print"), {}]:
        results["calls"].clear()
        if not opts:
            results["status"] = 200
        d = dr.deep_research("Copper Print", max_reads=2, rounds=1, **opts)
        assert [r["input_url"] for r in d["research"]["reads"]["attempts"]] == [A, B]
    results["status"] = 503
    d = dr.deep_research("site:docs.example.net Copper Print", max_reads=2, rounds=1)
    assert [r["input_url"] for r in d["research"]["reads"]["attempts"]] == [A, B]
    assert C not in [row["url"] for row in d["citations"]]


def test_retrieval_gap_shown_even_when_another_provider_found_something(results):
    results["reports"] = {"index": {"state": "usable"}, "second": {"state": "restricted"},
                          "third": {"state": "empty"}}
    d = dr.deep_research("Copper Print", max_reads=2, needs=["blueprint"], rounds=1)
    brief = render_brief(d)
    assert "访问受限（second）" in brief and "返回空列表（third）" in brief
    assert "有候选但未入选（index）" not in brief


def test_feedback_expires_after_other_reads_or_one_recovery():
    from wsc.search.frontier import LeadFrontier
    f = LeadFrontier()
    f.feedback(A, 1, 503, False)
    assert f.alternate(B, [B, C], {B: {"topic"}}) is None
    assert f.alternate(B, [B, C], {}) == (C, 1)
    f.feedback(C, 2, 200, True)
    assert f.alternate(B, [B, C], {}) == (C, 1)
    f.feedback(C, 3, 200, True)
    assert f.alternate(B, [B, C], {}) is None
    f.feedback(A, 4, 429, False)
    f.feedback(B, 5, 200, True)
    assert f.alternate(B, [B, C], {}) is None
