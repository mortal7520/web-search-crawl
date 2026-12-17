"""Ordered attempts, input positions, redirects and exact extraction coordinates."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import _research_lines, render_brief
from wsc.search.observation import EvidenceGraph
from wsc.search.planning import TaskSpec
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
A = "https://source.example/item?id=A"
B = "https://source.example/item?id=B"
C = "https://museum.example/original"


@pytest.mark.parametrize("budget,expected", [(0, ["unread"]*4), (1, ["cited", "unread", "cited", "unread"]),
                                              (2, ["cited", "failed", "cited", "unread"]),
                                              (3, ["cited", "failed", "cited", "cited"])])
def test_ordered_input_accounts_for_reuse_and_budget(monkeypatch, budget, expected):
    urls = [A, B, A, C]
    called = []

    def read(url, **opts):
        assert opts["exact_url"] and opts["respect_robots"]
        called.append(url)
        return Page(url=url, status=451 if url == B else 200, markdown="Evidence for ceramic glazes.",
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("closed pool"))
    monkeypatch.setattr(dr, "fetch", read)
    result = json.loads(research("ceramic glazes", sources=urls, max_reads=budget, rounds=3))
    ledger = result["research"]["reads"]
    inputs, attempts = ledger["inputs"], ledger["attempts"]
    assert len(called) == len(attempts) == budget
    assert [r["url"] for r in inputs] == urls
    assert [r["state"] for r in inputs] == expected
    assert [r["input_url"] for r in attempts] == [A, B, C][:budget]
    assert [r["remaining_total"] for r in attempts] == list(range(budget - 1, -1, -1))
    assert inputs[2]["same_as"] == 1 and "same_as" not in inputs[1]
    assert inputs[0].get("attempt") == inputs[2].get("attempt")
    assert "输入 3  与输入 1 同址" in render_brief(result)
    if budget >= 2:
        assert attempts[1]["failure"] == 1 and attempts[1]["status"] == 451
    if budget == 3:
        assert inputs[3]["citation"] == 2 and len(result["citations"]) == 2


def test_distinct_requests_can_share_a_landing_but_never_a_read(monkeypatch):
    hits = [dict(url=u, source="provider") for u in (A, B)]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=hits))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="ceramic glazes",
                                                         meta={"final_url": C}))
    r = dr.deep_research("ceramic glazes", rounds=1, max_reads=2)
    rows = r["research"]["reads"]["attempts"]
    assert [x["input_url"] for x in rows] == [A, B]
    assert [x["citation"] for x in rows] == [1, 1]
    assert len(r["citations"]) == 1 and r["citations"][0]["url"] == C
    assert all(x["providers"] == ["provider"] and x["url"] == C for x in rows)


def test_internal_ledger_also_scrubs_sources_and_distinguishes_metadata():
    # Public validation rejects these before any network access. Even callers
    # building a TaskSpec directly must never print userinfo as a receipt.
    source = "https://example:test-only@source.example/ref"
    assert dr.deep_research("look up", sources=[source])["error"] == "invalid_source"
    graph = EvidenceGraph("look up")
    graph.finish_round(dict(action="record", round=1), [],
                       [dict(url=source, status=200, verified_metadata=True)])
    spec = TaskSpec("look up", "supplied", "", (), 2, 1, 2, 1., sources=(source, source))
    ledger = graph.read_ledger(spec)
    assert "test-only" not in json.dumps(ledger)
    lines = _research_lines(dict(reads=ledger, cognition={"tiers": ["tier0"]}, anchors=[],
                                 entailment="unverified_without_model", claims=[], findings=[]))
    assert sum("仅元数据" in line for line in lines) == 2
