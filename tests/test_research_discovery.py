"""Active discovery keeps user scope and spends the same finite reads across all entry points."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import history
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research, research_start, research_step

dr = importlib.import_module("wsc.search.deep_research")
TOPIC = "reservoir flow"
ROOT, SPARE, LIMIT, EXTRA = ("https://guide.example/base", "https://other.example/control",
                            "https://guide.example/boundary", "https://gauge.example/measurement")
ALT = "pressure limits"
SECRET = "local check only"
PROSE = "The reservoir flow is controlled by the gauge. "


@pytest.fixture
def web(monkeypatch):
    asked, read = [], []
    routes = {TOPIC: [ROOT, SPARE], TOPIC + " " + ALT: [LIMIT], TOPIC + " limitations": [LIMIT]}

    def find(q, **kw):
        asked.append(q)
        hits = routes.get(q)
        return {"ok": hits is not None, "results": [
            dict(url=u, title="Operating guide", snippet=PROSE, source="local") for u in hits or []]}

    def fetch(url, **kw):
        assert kw["respect_robots"]
        read.append(url)
        return Page(url=url, status=200, markdown=PROSE + ("A closed gate prevents discharge." if url == LIMIT
                    else "Capacity is limited."), meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", find)
    monkeypatch.setattr(dr, "fetch", fetch)
    return asked, read, routes


@pytest.mark.parametrize("interface", ["cli", "mcp", "stepped"])
def test_two_reads_include_a_boundary_even_on_the_first_host(web, interface, capsys):
    asked, read, _ = web
    options = dict(angles=[ALT], max_reads=2, needs=[SECRET])
    if interface == "cli":
        assert main(["research", TOPIC, "--angle", ALT, "--max-reads", "2", "--need", SECRET,
                     "--cognition", "off"]) == 0
        out = json.loads(capsys.readouterr().out)
    elif interface == "mcp":
        out = json.loads(research(TOPIC, **options))
    else:
        m = json.loads(research_start(TOPIC, **options))
        assert not asked
        while "request" in m:
            m = json.loads(research_step(m["research_id"], m["continuation"]))
        out = m["result"]
    assert asked == [TOPIC, TOPIC + " " + ALT]
    assert read == [ROOT, LIMIT]
    assert out["research"]["reads"]["attempts"][-1]["reason"] == "perspective"
    assert [r["read_limit"] for r in out["rounds"]] == [1, 1]
    assert not out["research"]["findings"] and out["research"]["entailment"] == "unverified_without_model"


@pytest.mark.parametrize("scope", ["counterexample", "locate", "compare", "investigate"])
def test_direct_search_for_counterevidence_or_wait_for_base_observation(web, scope):
    asked, read, _ = web
    out = dr.deep_research(TOPIC, max_reads=2, max_fetch=1, purpose=scope)
    if scope != "locate":
        assert asked == [TOPIC, TOPIC + " limitations"] and read == [ROOT, LIMIT]
    else:
        assert TOPIC + " limitations" not in asked and read[0] == ROOT
    assert len(read) <= 2 and not out["research"]["findings"]


@pytest.mark.parametrize("failed", [[], None, [ROOT]])
def test_unhelpful_perspective_still_uses_the_unread_original(web, failed):
    asked, read, routes = web
    routes[TOPIC + " " + ALT] = failed
    out = dr.deep_research(TOPIC, max_reads=2, angles=[ALT])
    assert read == [ROOT, SPARE] and len(asked) == 2
    assert out["research"]["reads"]["attempts"][-1]["reason"] != "perspective"


def test_three_way_and_scope_boundary(web, monkeypatch, tmp_path):
    monkeypatch.setattr(history, "_ROOT", tmp_path / "history")
    asked, read, routes = web
    query = "site:guide.example " + TOPIC
    routes[query] = [ROOT, SPARE]
    routes[query + " " + ALT] = ["https://guide.example.attacker.test/p", LIMIT]
    routes[query + " gauge"] = [EXTRA, "https://docs.guide.example/detail"]
    opts = dict(angles=[ALT, "gauge"], rounds=3, max_reads=3)
    out = dr.deep_research(query, track="new", **opts)
    assert read == [ROOT, LIMIT, "https://docs.guide.example/detail"]
    assert asked == [query, query + " " + ALT, query + " gauge"]
    ref = out["tracking"]["ref"]
    assert not dr.deep_research(query, recall=ref)["ok"]
    assert dr.deep_research(query, recall=ref, **opts)["tracking"]["recalled"]
    assert len(asked) == len(read) == 3


@pytest.mark.parametrize("opts", [
    dict(angles=["site:other.test"]), dict(angles=["OR"]), dict(angles=["-exclude"]),
    dict(angles=["other/name"]), dict(angles=["a", "b", "c"]), dict(angles=[48]),
    dict(angles=[ALT], sources=[ROOT]), dict(angles=[ALT], schema_version=1), dict(angles=[ALT], target="name"),
    dict(angles=[], schema_version=1),
    dict(angles=[ALT], platform="github"), dict(angles=[ALT], purpose="locate"), dict(angles=[ALT], rounds=1),
])
def test_public_phrases_cannot_change_request_scope(web, opts):
    out = dr.deep_research(TOPIC, **opts)
    assert not out["ok"] and not web[0] and not web[1]


@pytest.mark.parametrize("limit", [0, 1])
def test_no_extra_reads_or_probes_when_exhausted(web, limit):
    dr.deep_research(TOPIC, max_reads=limit, angles=[ALT])
    assert len(web[1]) == limit and web[0] == [TOPIC]
