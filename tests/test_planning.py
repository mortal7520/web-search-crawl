"""The same research cycle must govern CLI, MCP and library calls."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.observation import Observation
from wsc.search.planning import Decision, ResearchPlan
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URLS = [f"https://sample.example/{i}" for i in range(7)]


def test_plan_replay_has_no_side_effects():
    o = Observation("sample")
    plan = ResearchPlan(o, (), limit=7, rounds=3, budget=4, timeout=5)
    initial = plan.decide([], [], [])
    assert initial.action == "discover" and initial.read_limit == 4
    logs = [dict(action="discover", query="sample", ok=True, fetched=4)]
    hits = [dict(url=URLS[4])]
    o.offer(hits[0], "sample", 5, 1)
    choice = plan.decide(logs, hits, [])
    assert choice == plan.decide(logs, hits, [])
    assert choice.action == "remaining" and choice.read_limit == 2
    assert not o.seen and o.remaining() == URLS[4:5]
    o.plan(URLS[4:5], 1)
    assert plan.decide(logs, hits, []).stop == "no_new_candidates"


@pytest.fixture
def routes(monkeypatch):
    queries, reads = [], []

    def search(q, **opts):
        queries.append(q)
        return {"ok": True, "results": [dict(url=u) for u in URLS]}

    def fetch(url, **opts):
        assert opts["respect_robots"] and url in URLS
        reads.append(url)
        if url in URLS[:4]:
            return Page(url=url, status=403, error="denied", title="pollution")
        return Page(url=url, status=200, markdown="Readable sample evidence.", meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    return queries, reads


@pytest.mark.parametrize("surface", ["library", "cli", "mcp"])
def test_trace_and_limits_across_surfaces(routes, surface, capsys):
    queries, reads = routes
    if surface == "cli":
        assert main(["research", "sample", "--limit", "7", "--rounds", "3"]) == 0
        data = json.loads(capsys.readouterr().out)
    elif surface == "mcp":
        data = json.loads(research("sample", limit=7, rounds=3))
    else:
        data = dr.deep_research("sample", limit=7, rounds=3)
    assert queries == ["sample"] and sorted(reads) == URLS
    assert [(r["action"], r["read_limit"], r["fetched"]) for r in data["rounds"]] == [
        ("discover", 4, 4), ("remaining", 2, 2), ("remaining", 2, 1)]
    assert len(data["failed_fetches"]) == 4
    assert [c["url"] for c in data["citations"]] == URLS[4:]
    assert data["evidence"]["halt"] == "round_limit"


def test_closed_scope_and_zero_budget(routes):
    queries, reads = routes
    d = dr.deep_research("sample", sources=URLS[4:], rounds=3, max_fetch=1)
    assert not queries and reads == [URLS[4]]
    assert d["rounds"][0]["action"] == "supplied" and d["evidence"]["halt"] == "closed_pool"
    empty = dr.deep_research("sample", max_fetch=0, rounds=3)
    assert empty["evidence"]["halt"] == "no_read_budget" and reads == [URLS[4]]
    assert empty["rounds"][0]["read_limit"] == 0
    assert "evidence" not in dr.deep_research("sample", schema_version=1)


def test_unknown_decision_cannot_open_a_route(routes):
    plan = ResearchPlan(Observation("sample"), (), limit=1, rounds=1, budget=1, timeout=5)
    with pytest.raises(ValueError):
        dr._discover(plan, Decision("unknown", "not sent", 1, ()), fresh=False)
    assert routes == ([], [])
