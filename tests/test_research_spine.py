"""Exercise the public entry points. Only the Internet boundary is substituted."""
import importlib
import json
import time

import pytest

from wsc.kernel.models import Page
from wsc.surfaces import mcp_search as mcp
from wsc.surfaces.cli import main

dr = importlib.import_module("wsc.search.deep_research")
URLS = ["https://station.example/first", "https://station.example/second", "https://lab.example/third"]
QUERY = "quartz calibration"
TEXT = ["Quartz calibration is optional.", "Quartz calibration was performed in May.",
        "Quartz calibration failed in freezing conditions."]


@pytest.fixture
def reads(monkeypatch):
    log = []
    for key in ("API_BASE", "API_MODEL", "API_CALLS", "LOCAL"):
        monkeypatch.delenv("WSC_RESEARCH_" + key, raising=False)
    monkeypatch.setenv("WSC_MCP_TRANSPORT", "stdio")
    monkeypatch.setattr(mcp, "_sessions", {})

    def search(q, **kw):
        return {"ok": True, "results": [dict(url=url, source="one") for url in URLS]}

    def read(url, **kw):
        assert kw["respect_robots"] is True
        log.append(url)
        return Page(url=url, status=200, markdown=TEXT[URLS.index(url)], meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    return log


def start(**opts):
    return json.loads(mcp.research_start(opts.pop("query", QUERY), **opts))


def send(message, proposal=None, **opts):
    return json.loads(mcp.research_step(message["research_id"], message["continuation"], proposal, **opts))


def test_same_closed_pool_via_cli_one_shot_and_stepping(reads, capsys):
    assert main(["research", QUERY, "--source", URLS[0], "--max-reads", "1", "--cognition", "off"]) == 0
    cli = json.loads(capsys.readouterr().out)
    direct = json.loads(mcp.research(QUERY, sources=URLS[:1], max_reads=1))
    assert cli["research"] == direct["research"]
    prompt = start(sources=URLS[:1], max_reads=1)
    assert len(reads) == 2
    first = send(prompt)
    assert first["request"]["method"] == "extract_claims"
    stepped = send(first)
    assert stepped["done"] and reads == [URLS[0]] * 3
    for key in ("task", "anchors", "artifacts", "entailment", "state"):
        assert stepped["result"]["research"][key] == cli["research"][key]
    assert not mcp._sessions


@pytest.mark.parametrize("purpose,expected", [("locate", 0), ("counterexample", 1)])
def test_nominations_cannot_add_sources_or_override_purpose_and_scope(reads, purpose, expected):
    first = start(query=f"site:station.example {QUERY}", purpose=purpose, max_reads=1)
    assert first["request"]["method"] == "compile_intent" and not reads
    entry = send(first, {"purpose": "investigate", "needs": ["quartz"]})
    assert entry["request"]["method"] == "propose_leads"
    menu = entry["request"]["arguments"]["evidence_summary"]["leads"]
    assert [u["url"] for u in menu] == URLS[:2]
    prompt = send(entry, [dict(lead_id="L3", reason="off-site"), dict(lead_id="L2", reason="unread test")])
    assert reads == [URLS[expected]] and prompt["request"]["method"] == "extract_claims"
    result = send(prompt)["result"]
    assert result["research"]["task"]["purpose"] == purpose
    assert result["evidence"]["assessment"]["reads"] == 1
    assert len(result["citations"]) == 1 and result["research"]["halt"] == "total_read_limit"


def test_new_domain_only_when_exploring_and_only_within_budget(reads):
    for purpose, expected in (("locate", 1), ("transfer", 2)):
        r = dr.deep_research(QUERY, max_reads=2, purpose=purpose)
        assert [c["url"] for c in r["citations"]] == [URLS[0], URLS[expected]]
        assert r["evidence"]["assessment"]["reads"] == 2


def test_step_bound_to_session_and_consumed_once(reads, monkeypatch):
    left = start(sources=URLS[:1])
    right = start(sources=URLS[1:2])
    assert not send({**left, "continuation": right["continuation"]})["ok"]
    assert not reads
    msg = send(left, {"budget": 99, "query": "side effect", "sources": URLS})
    assert not send(left)["ok"]
    assert reads == URLS[:1] and send(msg, cancel=True)["cancelled"]
    assert not send(msg)["ok"]
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 301)
    assert not send(right)["ok"] and not mcp._sessions and reads == URLS[:1]


def test_concurrency_and_transport_limits(reads, monkeypatch):
    tasks = [start() for _ in range(4)]
    assert start()["error"] == "session_limit"
    for task in tasks:
        assert send(task, cancel=True)["cancelled"]
    assert start(max_reads=25)["error"] == "invalid_session_scope"
    assert start(sources=["file:///blocked"])["error"] == "invalid_source"
    monkeypatch.setenv("WSC_MCP_TRANSPORT", "streamable-http")
    assert start()["error"] == "dedicated_stdio_required" and not reads


@pytest.mark.parametrize("body", ["\u200b\u3000\u200b", "\n\ufeff\u00a0", ""])
def test_failure_spends_a_slot_and_then_recovers(monkeypatch, reads, body):
    def read(url, **opts):
        reads.append(url)
        return Page(status=200, url=url, markdown=body if url == URLS[0] else TEXT[1])
    monkeypatch.setattr(dr, "fetch", read)
    for cap in (0, 1, 2):
        reads.clear()
        r = dr.deep_research(QUERY, max_fetch=1, max_reads=cap, rounds=3)
        assert reads == URLS[:cap]
        assert r["research"]["state"] == ("candidate" if cap == 2 else "missing")
        assert len(r["research"]["anchors"]) == int(cap == 2)
        assert len(r["failed_fetches"]) == min(cap, 1)


@pytest.mark.parametrize("case,accepted", [("distinct", True), ("siblings", False), ("shared", False), ("same_host", False),
                                            ("no_basis", False), ("unknown", False), ("locate", False)])
def test_claims_must_be_anchored_before_decisions(reads, monkeypatch, case, accepted):
    urls = [URLS[0], URLS[2 if case != "same_host" else 1]]
    if case == "siblings":
        urls = ["https://lab.example.org/notice", "https://station.example.org/notice"]
    texts = [TEXT[0], TEXT[-1]]
    if case == "shared":
        texts = [" ".join(texts)] * 2

    def read(url, **kw):
        return Page(status=200, url=url, markdown=texts[urls.index(url)], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    msg = send(start(sources=urls, purpose="locate" if case == "locate" else "compare"))
    for quote in (TEXT[0], TEXT[2]):
        anchor = msg["request"]["arguments"]["artifact_chunk"]["anchors"][0]
        msg = send(msg, [dict(quote=quote, anchor_id=anchor["anchor_id"], statement=quote,
                              relation="supports", inferred=False)])
    assert msg["request"]["method"] == "synthesize_delta"
    reviews = [dict(claim_id=f"C{i}", entailment="unknown" if case == "unknown" else "supported",
                    applies=True, reason="Both passages describe quartz testing.") for i in (1, 2)]
    change = dict(kind="independent_delta", main="C1", additional="C2",
                  before="Trust calibration at any temperature.",
                  changes_decision="Test calibration in freezing conditions before deployment.",
                  independence="" if case == "no_basis" else "A separate lab reports its own cold test.")
    r = send(msg, dict(reviews=reviews, findings=[change]))["result"]["research"]
    assert bool(r["findings"]) is accepted
    assert r["rejected_proposals"] == int(not accepted)

def test_reserved_record_precedes_a_soft_nomination(reads, monkeypatch):
    urls = [*URLS[:2], "https://museum.example/records/173"]
    rows = [dict(url=url, title="Quartz calibration in collections" if i == 2 else "")
            for i, url in enumerate(urls)]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=rows))
    monkeypatch.setattr(dr, "fetch", lambda url, **kw: Page(url=url, status=200, markdown=TEXT[0]))
    msg = send(start(max_reads=2, rounds=1, purpose="investigate"))
    msg = send(msg, [{"lead_id": "L1", "reason": "start from the top"},
                     {"lead_id": "L2", "reason": "a less relevant article"}])
    while not msg.get("done"):
        msg = send(msg)
    assert [p["url"] for p in msg["result"]["fetched"]] == [urls[0], urls[2]]
