"""Decision receipts use previous source spans only. New searches remain under caller control."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import history
from wsc.search.brief import render_brief
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research, research_start, research_step

dr = importlib.import_module("wsc.search.deep_research")
URL = "https://guide.example/board"
QUERY = "reservoir calibration private-task"
RULE = "The reservoir calibration board accepts probes."
PERIOD = "valid through March 2028"
CAVEAT = f"Probe support is {PERIOD}."
BODY = RULE + " " + CAVEAT
REASON = "Private analyst notes must not be serialized in the receipt."


@pytest.fixture
def material(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "_ROOT", tmp_path / "receipts")
    pages = {URL: BODY}
    calls = []

    def read(url, **kw):
        assert kw["respect_robots"] and kw["exact_url"]
        calls.append((url, kw["use_cache"]))
        if url not in pages:
            return Page(url=url, status=403, error="refused")
        return Page(url=url, status=200, markdown=pages[url], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("unrequested search"))
    return pages, calls


def advance(m, value=None):
    return json.loads(research_step(m["research_id"], m["continuation"], value))


def save(period=PERIOD, track="new"):
    m = advance(json.loads(research_start(QUERY, sources=[URL], track=track, needs=["calibration"])))
    spans = m["request"]["arguments"]["artifact_chunk"]["anchors"]
    proposals = [dict(quote=q, statement=q, relation=role, inferred=False,
                      anchor_id=next(a["anchor_id"] for a in spans if q in a["excerpt"]))
                 for q, role in ((RULE, "supports"), (CAVEAT, "limits"))]
    m = advance(m, proposals)
    reviews = [dict(claim_id=k, applies=True, entailment="supported", reason=REASON) for k in ("C1", "C2")]
    reviews[1]["effective_period"] = period
    finding = dict(kind="original_detail", main="C1", additional="C2", independence="",
                   before="Keep the probes indefinitely.", changes_decision="Schedule a new check before expiry.")
    return advance(m, dict(reviews=reviews, findings=[finding]))["result"]


def test_step_cli_offline_and_recovery_keep_original_basis(material, capsys):
    pages, calls = material
    first = save()
    base = first["tracking"]
    assert not base["recheck"]
    assert "D1" in render_brief(first) and "N1" in render_brief(first)
    assert {p["item"] for p in base["basis"]} == {"N1", "D1"}
    saved = json.dumps(history._read(base["ref"]))
    assert REASON not in saved and "private-task" not in saved and "Keep the probes" not in saved
    for p in base["basis"]:
        assert BODY[p["start"]:p["end"]] == p["excerpt"] and p["observed_at"] == base["time"]
    bound = next(p for p in base["basis"] if p["role"] == "additional")
    time = bound["effective_period"]
    assert BODY[time["start"]:time["end"]] == PERIOD
    pages.clear()
    failed = json.loads(research(QUERY, sources=[URL], track=base["ref"], needs=["calibration"]))
    assert all(p["state"] == "not_observed" for p in failed["tracking"]["recheck"])
    assert "不能据此推翻" in render_brief(failed)
    pages[URL] = RULE + " Probe support was removed."
    args = ["research", QUERY, "--source", URL, "--need", "calibration", "--cognition", "off"]
    assert main(args + ["--track", failed["tracking"]["ref"]]) == 0
    current = json.loads(capsys.readouterr().out)
    tracker = current["tracking"]
    assert tracker["basis"] == base["basis"]
    assert {(p["role"], p["state"]) for p in tracker["recheck"] if p["item"] == "D1"} == {
        ("main", "context_changed"), ("additional", "passage_missing")}
    assert current["research"]["entailment"] == "unverified_without_model"
    assert "待复核  D1 补充" in render_brief(current) and PERIOD in render_brief(current)
    assert main(args + ["--recall", tracker["ref"]]) == 0
    recalled = json.loads(capsys.readouterr().out)
    assert recalled["tracking"]["recheck"] == tracker["recheck"]
    assert calls == [(URL, False)] * 3
    pages[URL] = BODY
    recovered = json.loads(research(QUERY, sources=[URL], track=tracker["ref"], needs=["calibration"]))
    assert all(not p["needs_review"] for p in recovered["tracking"]["recheck"])
    assert calls == [(URL, False)] * 4


def test_no_invented_period_or_default_receipt(material):
    assert "tracking" not in save(track=None) and not history._ROOT.exists()
    result = save("until 2050")
    assert all(not p["effective_period"] for p in result["tracking"]["basis"])
    assert "2050" not in render_brief(result)
    assert material[1] == [(URL, True), (URL, False)]
    assert result["research"]["rejected_proposals"] == 1


def test_tier_zero_tracks_only_explicit_spans_and_legacy_receipts(material):
    d = dr.deep_research(QUERY, sources=[URL], needs=["calibration", "not-present"], track="new")
    assert [p["item"] for p in d["tracking"]["basis"]] == ["N1"]
    assert d["tracking"]["basis"][0]["effective_period"] is None
    legacy = history.recalled("old", dict(time="past", previous="", gaps=[], pages={}))
    assert not legacy["basis"] and not legacy["recheck"]
