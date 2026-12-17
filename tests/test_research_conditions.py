"""The same task must account for each condition without inventing a yes/no answer."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.cognition import Cognition, UNVERIFIED
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
A, B, C = ("https://handbook.example/" + x for x in ("install", "quickstart", "limits"))


@pytest.fixture
def guide(monkeypatch):
    searches = []
    reads = []
    pages = {
        A: "Pixel Mill can run with Docker. [version](https://docs.example/premium) for the web.",
        B: "Pixel Mill quickstart. The product supports Docker for local testing.",
        C: "Pixel Mill keeps an offline archive. Exports cost one credit per run.",
    }

    def search(q, **opts):
        searches.append(q)
        return dict(ok=True, results=[dict(title=t, url=u, source="guide") for u, t in
                    [(A, "Pixel Mill setup"), (B, "Docker examples"), (C, "Pixel Mill offline archive")]])

    def read(u, **opts):
        assert opts["respect_robots"]
        reads.append(u)
        return Page(url=u, status=200, markdown=pages[u], meta={"final_url": u})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    return searches, reads, pages


def test_two_slots_include_uncovered_condition_and_do_not_assert_entailment(guide):
    q = "Pixel Mill"
    needs = ["Docker", "offline archive", "premium", "run without Docker"]
    d = json.loads(research(q, needs=needs, max_reads=2, rounds=1))
    searched, reads, pages = guide
    assert searched == [q] and reads == [A, C]
    r = d["research"]
    assert r["reads"]["attempts"][1]["reason"] == "pending_criterion"
    assert [row["term"] for row in r["criteria"]] == needs
    assert [row["state"] for row in r["criteria"]] == ["located", "located", "missing", "related"]
    assert all(row["entailment"] == UNVERIFIED for row in r["criteria"])
    for c in r["criteria"][:2]:
        a = next(a for a in r["anchors"] if a["anchor_id"] == c["anchors"][0])
        url = d["citations"][a["citation"]-1]["url"]
        assert c["term"] in pages[url][a["start"]:a["end"]]
    assert "premium" in render_brief(d) and not r["claims"]
    assert not r["criteria"][2]["anchors"]


def test_explicit_scope_never_reordered_for_checklist(guide):
    r = dr.deep_research("Pixel Mill", sources=[B, A, C], max_reads=2, needs=["offline archive"])
    assert guide[0] == [] and guide[1] == [B, A]
    assert r["research"]["criteria"][0]["state"] == "missing"
    assert r["research"]["reads"]["inputs"][-1]["state"] == "unread"


def test_host_may_add_a_check_but_cannot_drop_user_check_or_change_query(guide):
    runner = dr.deep_research("Pixel Mill", needs=["offline archive"], cognition=Cognition(hosted=True),
                              max_reads=2, rounds=1)
    first = next(runner)
    assert first["arguments"]["context"]["needs"] == ["offline archive"]
    step = runner.send({"purpose": "investigate", "needs": ["Docker", "offline archive"]})
    try:
        while True:
            step = runner.send(None)
    except StopIteration as done:
        result = done.value
    assert guide[0] == ["Pixel Mill"]
    assert [(x["term"], x["origin"]) for x in result["research"]["criteria"]] == [
        ("offline archive", "user"), ("Docker", "proposal")]


@pytest.mark.parametrize("value", [True, "hello", [" "], [42], ["x"] * 9, ["x" * 161]])
def test_bad_conditions_stop_before_io(guide, value):
    assert not dr.deep_research("Pixel Mill", needs=value)["ok"]
    assert not guide[0] and not guide[1]


def test_no_read_can_never_be_coverage(guide):
    result = dr.deep_research("Pixel Mill", max_reads=0, needs=["Docker"])
    assert result["research"]["criteria"][0]["state"] == "missing" and not guide[1]


def test_a_different_page_does_not_count_for_a_bound_target(guide, monkeypatch):
    def read(url, **kw):
        return Page(url=url, status=200, title="Pixel Mill" if url == A else "Other", meta={"final_url": url},
                    markdown="Pixel Mill supports Docker." if url == A else "Pixel Mill adds offline archive.")
    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research("Pixel Mill", target="Pixel Mill", needs=["offline archive"], rounds=1, max_reads=3)
    assert d["research"]["criteria"][0]["state"] == "missing"


def test_receipts_include_user_criteria_and_keep_previous_no_need_identity(guide, monkeypatch, tmp_path):
    from wsc.search import history
    monkeypatch.setattr(history, "_ROOT", tmp_path)
    d = dr.deep_research("Pixel Mill", sources=[A], needs=["Docker"], track="new")
    ref = d["tracking"]["ref"]
    assert dr.deep_research("Pixel Mill", sources=[A], recall=ref)["error"] == "different_research_scope"
    assert dr.deep_research("Pixel Mill", sources=[A], needs=["Docker"], recall=ref)["ok"]
    assert len(guide[1]) == 1


@pytest.mark.parametrize("correct", [False, True])
def test_version_checklist_uses_the_verified_scope_only(monkeypatch, correct):
    v = "1706.03762v1"
    def read(url, **kw):
        assert kw["respect_robots"]
        stamp = v if correct else v[:-1] + "2"
        return Page(url=url, title=f"[{stamp}] Prior art", status=200, meta={"final_url": url},
                    markdown=f"**arXiv:{stamp}**\n> Abstract: offline archive for researchers.")
    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research(v, needs=["offline archive"])
    check, = result["research"]["criteria"]
    assert bool(result["citations"]) == correct
    assert (check["state"] == "located") == correct
    if not correct:
        assert not check["anchors"] and check["state"] == "missing"
    assert check["scope"] == "selected_passages"


def test_repeated_preview_does_not_erase_early_condition_hint():
    from wsc.search.observation import EvidenceGraph
    t = EvidenceGraph("Pixel Mill")
    t.conditions = {"offline archive": [], "export": []}
    for preview in ["offline archive", "EXPORT", "Version 2", "offline archive"]:
        t.offer(dict(url=A, title="Pixel Mill", snippet=preview), "Mill", 2, 1)
    assert t.discovery[A]["need_hints"] == ["offline archive", "export"]


def test_mcp_step_keeps_user_conditions_even_if_host_skips(guide):
    from wsc.surfaces.mcp_search import research_start, research_step

    msg = json.loads(research_start("Pixel Mill", max_reads=2, rounds=1, needs=["offline archive"]))
    assert msg["request"]["arguments"]["context"]["needs"] == ["offline archive"]
    for _ in range(12):
        msg = json.loads(research_step(msg["research_id"], msg["continuation"]))
        if msg["done"]:
            break
    check, = msg["result"]["research"]["criteria"]
    assert check["term"] == "offline archive" and check["state"] == "located"
    assert guide[1] == [A, C] and check["entailment"] == UNVERIFIED


def test_shared_menu_is_not_a_condition_of_the_other_installation(monkeypatch):
    nav = "1. [Install for Windows](/desktop/windows)\n      * [Ollama](/local/ollama)\n\n"
    pages = {A: nav + "Install for Windows\n\n# Windows installation\n\nThe client runs on Windows 11.",
             B: nav + "# Container setup\n\nSet the server port."}
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=pages[u],
                                                          meta={"final_url": u}))
    d = dr.deep_research("Install", purpose="compare", sources=[A, B], needs=["Windows", "Ollama"])
    r = d["research"]
    first, second = r["matrix"]
    assert [c["state"] for c in first["cells"]] == ["located", "link_only"]
    assert all(c["state"] == "link_only" for c in second["cells"])
    a = next(x for x in r["anchors"] if x["anchor_id"] == first["cells"][0]["anchors"][0])
    assert a["excerpt"] == "The client runs on Windows 11."
    assert "仅链接" in render_brief(d) and not r["findings"]


def test_only_link_labels_do_not_trigger_claim_extraction(monkeypatch):
    nav = "- [Install for Windows](https://other.example/setup)"
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=nav, meta={"final_url":u}))
    runner = dr.deep_research("Install for Windows", sources=[A], needs=["Windows"], cognition=Cognition(hosted=True))
    next(runner)
    with pytest.raises(StopIteration) as done:
        runner.send(None)
    r = done.value.value["research"]
    assert r["criteria"][0]["state"] == "link_only" and not r["claims"]


@pytest.mark.parametrize("purpose", ["compare", "investigate"])
def test_link_only_is_not_coverage_and_does_not_displace_related_prose(monkeypatch, purpose):
    label = "[Total hours](/more)"
    body = "Total processing time is currently under review."
    pages = {A: label, B: body, C: label + "\n" + body}
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=pages[u], meta={"final_url":u}))
    d = dr.deep_research("Total", sources=[A, B, C], purpose=purpose, needs=["Total hours"])
    report = d["research"]
    c, = report["criteria"]
    assert c["state"] == "related"
    assert [(a["citation"], a["excerpt"]) for a in report["anchors"]
            if a["anchor_id"] in c["anchors"] and a["role"] != "link_label"] == [(2, body), (3, body)]
    assert "仅链接 " in render_brief(d)
    if purpose == "compare":
        assert [c["state"] for c in report["matrix"][0]["cells"]] == ["link_only", "related", "related"]


def test_plain_heading_long_destination_and_literal_word_wrap_are_distinct():
    from wsc.search.aliases import locate_title

    def find(text):
        return locate_title(text, "Total hours", exact=True, whole=True)

    assert "match" not in find("# Total hours")
    assert find("Total\nhours are tracked.")["match"] == "soft_wrap"
    assert find("[Total hours](/" + "x" * 280 + ")")["link_only"]
    assert find("[Total\nhours](/faq)\n# Total hours")["excerpt"] == "# Total hours"
    assert find("# Total hours\n\nThe Total\nhours depend on timing.")["match"] == "soft_wrap"
