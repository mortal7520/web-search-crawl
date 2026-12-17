"""An explicit receipt records what was actually observed, with no implicit network replay."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import history
from wsc.search.brief import render_brief
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
ONE, TWO = "https://one.example/a", "https://two.example/b"
QUERY = "LUMA vs VELA parallel imports"
LIMIT = "LUMA requires a license for parallel imports."
OTHER = "VELA can only run parallel imports on Linux."


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "_ROOT", tmp_path / "receipts")
    pages = {ONE: LIMIT, TWO: OTHER}
    calls = []

    def read(url, **opts):
        assert opts["respect_robots"] and opts["exact_url"]
        calls.append((url, opts["use_cache"]))
        if url not in pages:
            return Page(url=url, status=451, error="disallowed_by_robots_txt")
        return Page(url=url, status=200, markdown=pages[url], meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("closed pool"))
    monkeypatch.setattr(dr, "fetch", read)
    return pages, calls


def run(ref="new", urls=(ONE,)):
    return dr.deep_research(QUERY, sources=list(urls), track=ref)


def test_explicit_cli_mcp_round_trip_and_immutable_previous(pool, capsys):
    _, calls = pool
    assert main(["research", QUERY, "--source", ONE]) == 0
    assert "tracking" not in json.loads(capsys.readouterr().out) and not history._ROOT.exists()
    assert main(["research", QUERY, "--source", ONE, "--track", "new"]) == 0
    base = json.loads(capsys.readouterr().out)["tracking"]
    result = json.loads(research(QUERY, sources=[TWO, ONE], track=base["ref"]))
    data = result["tracking"]
    assert data["previous"] == base["ref"] != data["ref"]
    assert [x["state"] for x in data["changes"]] == ["added", "same"]
    assert data["changes"][0]["new_conditions"] == ["VELA"]
    assert "上次没有定位到VELA" in render_brief(result)
    assert "missing_option_conditions" in data["previous_gaps"] and not data["gaps"]
    saved = research(QUERY, sources=[ONE], brief=True, recall=base["ref"])
    assert LIMIT in saved and OTHER not in saved and "离线回看" in saved
    assert main(["research", QUERY, "--source", ONE, "--source", TWO, "--recall", data["ref"]]) == 0
    assert json.loads(capsys.readouterr().out)["tracking"]["previous"] == base["ref"]
    assert len(calls) == 4 and calls[0][1] and not any(cached for _, cached in calls[1:])


def test_late_quote_change_and_unrelated_revision(pool):
    pages, _ = pool
    pages[ONE] = "Miscellaneous. " * 540 + "\n\n" + LIMIT
    before = run()["tracking"]
    page = before["changes"][0]["after"]
    assert page["points"][0]["start"] > 6000
    pages[ONE] = "New title.\n\n" + pages[ONE]
    moved = run(before["ref"])["tracking"]["changes"][0]
    assert moved["state"] == "text_changed" and not moved["missing"]
    pages[ONE] = pages[ONE].replace("a license", "two workers")
    result = run(before["ref"])
    diff = result["tracking"]["changes"][0]
    assert diff["state"] == "passage_missing" and 0 in diff["missing"]
    brief = render_brief(result)
    assert LIMIT in brief and "two workers" in brief


def test_refusal_is_not_retraction(pool):
    pages, _ = pool
    first = run()["tracking"]
    del pages[ONE]
    result = run(first["ref"])
    assert not result["ok"] and not result["citations"]
    assert result["tracking"]["changes"][0]["state"] == "not_observed"
    assert "不能据此推翻" in render_brief(result)


def test_wrong_scope_or_corrupt_receipt_never_fetches(pool):
    _, calls = pool
    base = run(urls=[ONE, TWO])["tracking"]["ref"]
    for q, urls in [("Other", [ONE, TWO]), (QUERY, [ONE]), (QUERY, None)]:
        res = dr.deep_research(q, sources=urls, track=base)
        assert res["error"] == "different_research_scope"
    for bad in ["", "../test", "0"*64, base[:16], base.upper()]:
        assert not dr.deep_research(QUERY, sources=[ONE], recall=bad)["ok"]
    assert not dr.deep_research(QUERY, sources=[ONE], track="new", recall=base)["ok"]
    file, = history._ROOT.rglob("*.md")
    file.write_text("{}", encoding="utf8")
    assert run(base, [ONE, TWO])["error"] == "unavailable_receipt"
    assert len(calls) == 2


def test_module_switch_and_write_failure(pool, monkeypatch):
    _, calls = pool
    with monkeypatch.context() as m:
        m.setattr(history, "is_module_enabled", lambda name: name != "warc_io")
        assert run()["error"] == "tracking_disabled" and not calls
    monkeypatch.setattr(history, "store_markdown_blob", lambda *a, **kw: "")
    result = run()
    assert not result["ok"] and result["error"] == "receipt_write_failed"
    assert result["citations"] and "未保存" in render_brief(result)


def test_untracked_query_and_credential_are_not_copied_to_receipt(pool):
    pages, _ = pool
    pages[ONE] = "Exports data is at https://one.example/file?token=FAKE_EXAMPLE and more."
    result = dr.deep_research("Exports data", track="new", sources=[ONE])
    assert result["ok"]
    file, = history._ROOT.rglob("*.md")
    assert "FAKE_EXAMPLE" not in file.read_text(encoding="utf8")
    assert '"query"' not in file.read_text(encoding="utf8")


def test_general_qualification_is_not_a_blank_option(pool):
    pages, _ = pool
    pages[ONE] = "LUMA supports parallel exports."
    pages[TWO] = "LUMA does not support parallel exports on shared drives."
    query = "LUMA parallel exports"
    first = dr.deep_research(query, sources=[ONE], track="new")
    second = dr.deep_research(query, sources=[ONE, TWO], track=first["tracking"]["ref"])
    addition = second["tracking"]["changes"][1]
    assert addition["new_general_condition"] and addition["new_conditions"] == []
    assert "本次补到了上次未定位的适用条件" in render_brief(second)


def test_user_body_evidence_survives_truncation_and_offline_recall(pool):
    pages, calls = pool
    pages[ONE] = "Calibration reference. " * 400 + "A special phase shift measured."
    q = "Calibration，正文必须包含“phase shift”"
    data = dr.deep_research(q, sources=[ONE], track="new")
    assert "phase shift" not in data["fetched"][0]["markdown"]
    assert data["evidence"]["assessment"]["status"] == "text_located"
    point = next(c for c in data["evidence"]["assessment"]["checks"] if c["kind"] == "literal")["points"][0]
    assert pages[ONE][point["start"]:point["end"]] == point["excerpt"]
    recalled = dr.deep_research(q, sources=[ONE], recall=data["tracking"]["ref"])
    assert "A special phase shift measured." in render_brief(recalled)
    assert len(calls) == 1


def test_evidence_boundary_survives_new_sources_failure_and_recall(pool):
    pages, calls = pool
    q = "calibration，正文必须包含“quartz”和“drift”"
    pages[ONE] = "calibration using quartz"
    pages[TWO] = "calibration using quartz with drift correction"
    first = dr.deep_research(q, sources=[ONE], track="new")["tracking"]
    assert first["outcome"]["supported_by"] == []
    found = dr.deep_research(q, sources=[ONE, TWO], track=first["ref"])
    second = found["tracking"]
    assert second["previous_outcome"] == first["outcome"]
    assert second["outcome"]["supported_by"] == [TWO]
    assert "本次已找到  " + TWO in render_brief(found)
    del pages[TWO]
    missing = dr.deep_research(q, sources=[ONE, TWO], track=second["ref"])
    assert "本次未能再次核实上次的依据" in render_brief(missing)
    count = len(calls)
    saved = dr.deep_research(q, sources=[ONE, TWO], recall=second["ref"])
    brief = render_brief(saved)
    assert "当时支持判断的来源  " + TWO in brief
    assert brief.count("calibration using quartz with drift correction") == 1
    assert "quartz、drift" in brief and "calibration using quartz\n" not in brief
    assert len(calls) == count


def test_old_receipt_does_not_imply_a_previous_negative():
    legacy = history.recalled("old", dict(time="then", previous="", gaps=[], pages={}))
    text = render_brief(dict(query="test", tracking=legacy))
    assert "离线回看" in text and "当时没有" not in text
