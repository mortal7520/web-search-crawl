"""An indexed page and a topical source are different units of coverage."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.surfaces.mcp_search import research
from wsc.surfaces.cli import main

dr = importlib.import_module("wsc.search.deep_research")
Q = "how to survey tides with CoastWatch"
HOME, GUIDE = "https://coastwatch.example/", "https://coastwatch.example/guide"
WORD, SECOND = "https://glossary.example/with", "https://wordbook.example/how"
TERM = "tidal datum"
OTHER = "https://other.example/not-an-index-hit"
MATCH = "The CoastWatch manual lists the tidal datum for each sensor."


@pytest.fixture
def run(monkeypatch):
    state = dict(queries=[], reads=[], first=[WORD, SECOND], follow=[GUIDE], pages={
        WORD: "How to use the word with in a sentence.",
        SECOND: "How is an adverb in this glossary.",
        HOME: "CoastWatch public release.\n\n[tidal datum](" + OTHER + ")",
        GUIDE: MATCH,
    }, titles={HOME: "CoastWatch", GUIDE: "CoastWatch tide manual", WORD: "how", SECOND: "with"})

    def search(q, **options):
        state["queries"].append(q)
        return dict(ok=True, results=[dict(url=url, title=state["titles"].get(url, "how"),
                                          source=state.get("channels", {}).get(url, "public")) for url in
                                      state["first" if len(state["queries"]) == 1 else "follow"]])

    def fetch(url, **options):
        assert options["respect_robots"]
        state["reads"].append(url)
        if status := state.get("failures", {}).get(url):
            return Page(url=url, status=status, error="read unavailable")
        return Page(url=url, title=state.get("fetched_titles", {}).get(url, ""), status=200, markdown=state["pages"][url],
                    meta={"final_url": state.get("redirect", {}).get(url, url)})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    return state


def test_no_source_for_generic_hits_only_cli(run, capsys):
    main(["research", Q, "--need", TERM, "--max-reads", "2", "--rounds", "1", "--cognition", "off"])
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and data["error"] == "topic_unverified"
    assert run["queries"] == [Q] and run["reads"] == [WORD, SECOND]
    assert not data["citations"] and not data["research"]["anchors"]
    assert [r["state"] for r in data["research"]["reads"]["attempts"]] == ["unmatched"] * 2


@pytest.mark.parametrize("weak", [
    "[CoastWatch](https://unrelated.example/)", "How to read CoastWatcher.",
    "Overview https://invalid.example/CoastWatch", "See [the survey](/CoastWatch).",
])
def test_missed_subject_keeps_one_read_for_user_name_without_sending_need(run, weak):
    run["pages"][WORD] = weak
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["queries"] == [Q, "CoastWatch"] and run["reads"] == [WORD, GUIDE]
    assert data["evidence"]["unmatched_reads"] == [WORD]
    assert [c["url"] for c in data["citations"]] == [GUIDE]
    r = data["research"]
    assert r["criteria"][0]["state"] == "located" and r["entailment"] == "unverified_without_model"
    assert r["anchors"] and all(MATCH[p["start"]:p["end"]] == p["excerpt"] for p in r["anchors"])


def test_already_indexed_subject_gets_spare_slot_before_new_lookup(run):
    run.update(first=[WORD, SECOND, GUIDE])
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["queries"] == [Q] and run["reads"] == [WORD, GUIDE]
    assert data["research"]["criteria"][0]["state"] == "located"


@pytest.mark.parametrize("redirect", [False, True])
def test_verified_name_site_can_focus_search_but_cannot_supply_urls(run, redirect):
    run.update(first=[HOME, WORD], follow=[OTHER, GUIDE])
    if redirect:
        run["redirect"] = {GUIDE: OTHER}
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["queries"] == [Q, "site:coastwatch.example " + Q]
    assert run["reads"] == [HOME, GUIDE]
    if redirect:
        assert data["fetched"][1]["error"] == "off_site"
    assert data["research"]["criteria"][0]["state"] == ("link_only" if redirect else "located")


@pytest.mark.parametrize("first", ["https://coastwatch.example.trick.org/", "https://other.example/"])
def test_never_invent_host_or_use_page_claimed_address(run, first):
    run.update(first=[first], follow=[])
    run["pages"][first] = run["pages"][HOME]
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert not any("site:" in q or TERM in q or "other.example" in q for q in run["queries"])
    assert run["reads"] == [first] and data["research"]["criteria"][0]["state"] == "link_only"


@pytest.mark.parametrize("body", [
    "CoastWatch lists a tide table for every site.",
    "The COASTWATCH survey includes stations in Norway.",
])
def test_named_body_keeps_a_candidate(run, body):
    run["pages"][WORD] = body
    data = json.loads(research(Q, needs=[TERM], max_reads=1, rounds=2))
    assert run["reads"] == [WORD] and run["queries"] == [Q]
    assert data["citations"][0]["url"] == WORD


@pytest.mark.parametrize("kind", ["supplied", "site", "explore", "ordinary", "no_budget"])
def test_never_reinterpret_explicit_scope_or_increase_allowance(run, kind):
    opts = dict(needs=[TERM], max_reads=1, rounds=1)
    q = Q
    if kind == "supplied":
        opts["sources"] = [WORD]
    elif kind == "site":
        q = "site:glossary.example " + Q
    elif kind == "explore":
        opts["purpose"] = "discover"
    elif kind == "no_budget":
        opts["max_reads"] = 0
    else:
        opts.pop("needs")
        q = "how to survey tides"
    data = json.loads(research(q, **opts))
    assert run["reads"] == ([] if kind == "no_budget" else [WORD])
    assert run["queries"] == ([] if kind == "supplied" else [q])
    if kind != "no_budget":
        assert data["citations"][0]["url"] == WORD


def test_inferred_site_search_does_not_silently_read_offsite_or_stale_tail(run):
    run.update(first=[HOME, WORD], follow=[OTHER])
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["queries"] == [Q, "site:coastwatch.example " + Q]
    assert run["reads"] == [HOME] and WORD in data["evidence"]["unread"]
    assert data["research"]["criteria"][0]["state"] == "link_only"


def test_one_per_round_can_read_an_already_indexed_lead(run):
    run.update(first=[WORD, SECOND, GUIDE], follow=[])
    data = json.loads(research(Q, needs=[TERM], max_fetch=1, max_reads=2, rounds=2))
    assert run["queries"] == [Q] and run["reads"] == [WORD, GUIDE]
    assert data["research"]["criteria"][0]["state"] == "located"

@pytest.mark.parametrize("checklist", [[], [TERM]])
@pytest.mark.parametrize("status,expected", [(451, GUIDE), (404, GUIDE), (200, HOME)])
def test_missing_first_body_is_not_evidence_for_channel_diversity(run, checklist, status, expected):
    run.update(first=[WORD, GUIDE, HOME], channels={HOME: "different"})
    run["titles"][GUIDE] += " " + TERM
    run["pages"][WORD] = "An introduction to CoastWatch for local survey teams."
    if status != 200:
        run["failures"] = {WORD: status}
    elif checklist:
        # No checklist gap should override the positive diversity control.
        run["pages"][WORD] += " It names the tidal datum."
    data = json.loads(research(Q, needs=checklist, max_reads=2, rounds=1))
    assert run["reads"] == [WORD, expected] and run["queries"] == [Q]
    if status != 200:
        assert data["citations"][0]["url"] == GUIDE
        assert data["research"]["reads"]["attempts"][0]["state"] == "failed"
    else:
        assert data["citations"][1]["discovery"]["reason"] == "additional_provider"


def test_generic_title_is_weaker_than_an_indexed_match_for_the_missing_condition(run):
    run.update(first=[HOME, SECOND, GUIDE])
    run["titles"].update({SECOND: "CoastWatch homepage", GUIDE: "CoastWatch survey tidal datum"})
    result = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["reads"] == [HOME, GUIDE] and run["queries"] == [Q]
    assert result["research"]["criteria"][0]["state"] == "located"


def test_name_only_hit_cannot_block_site_search_after_a_directory(run):
    run.update(first=[HOME, SECOND])
    run["titles"][SECOND] = "CoastWatch general news"
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["queries"] == [Q, "site:coastwatch.example " + Q]
    assert run["reads"] == [HOME, GUIDE] and data["research"]["criteria"][0]["state"] == "located"

@pytest.mark.parametrize("weak", ["How to use the word with in a sentence.", "A visitor survey on the shop floor."])
@pytest.mark.parametrize("limit", [1, 2])
def test_plain_named_research_needs_more_than_one_common_word(run, weak, limit):
    run["pages"][WORD] = weak
    data = json.loads(research(Q, max_reads=limit, rounds=1))
    assert run["reads"] == run["first"][:limit] and not data["citations"]
    assert data["evidence"]["unmatched_reads"] == run["reads"]
    assert not data["ok"] and data["error"] == "topic_unverified"


@pytest.mark.parametrize("body", [
    "观测站使用CoastWatch收集数据，测量前需校准。",
    "Gebruik de CoastWatch toepassing voor deze gegevens.",
])
def test_plain_research_keeps_the_subject_across_scripts(run, body):
    run["pages"][WORD] = body
    data = json.loads(research(Q, max_reads=1, rounds=1))
    assert data["citations"][0]["url"] == WORD
    assert data["research"]["entailment"] == "unverified_without_model"


@pytest.mark.parametrize("needs", [[], [TERM]])
def test_another_product_meeting_criteria_cannot_stand_in_for_named_project(run, needs):
    run["pages"][WORD] = "BayTide can survey tides with a tidal datum from an older register."
    data = json.loads(research(Q, needs=needs, max_reads=1, rounds=1))
    assert run["reads"] == [WORD] and not data["citations"]
    assert data["research"]["reads"]["attempts"][0]["state"] == "unmatched"
    assert not data["research"]["anchors"]


def test_directory_with_indexed_condition_preserves_last_read_across_rounds(run):
    run.update(first=[HOME, SECOND, GUIDE], follow=[])
    run["titles"][GUIDE] = "CoastWatch tidal datum"
    data = json.loads(research(Q, needs=[TERM], rounds=2, max_reads=2, max_fetch=1))
    assert run["queries"] == [Q] and run["reads"] == [HOME, GUIDE]
    assert data["research"]["criteria"][0]["state"] == "located"


def test_menu_before_real_body_does_not_hide_subject(run):
    run["pages"][WORD] = "[CoastWatch](/)\n\n# Survey\n\n" + MATCH
    data = json.loads(research(Q, max_reads=1, rounds=1))
    assert data["citations"][0]["url"] == WORD


def test_redirected_directory_cannot_supply_scope(run):
    run.update(first=[HOME], follow=[], redirect={HOME: OTHER})
    data = json.loads(research(Q, needs=[TERM], max_reads=2, rounds=2))
    assert run["reads"] == [HOME] and all("site:" not in q for q in run["queries"])
    assert data["research"]["criteria"][0]["state"] == "link_only"


@pytest.mark.parametrize("body", [
    "The survey of tides is available under the coastal observatory's old name.",
    "The tidal datum for the region is in the June register.",
])
@pytest.mark.parametrize("associated", [False, True])
def test_shared_words_need_a_subject_on_the_fetched_page_not_in_search(run, body, associated):
    run["pages"][WORD] = body
    run["titles"][WORD] = "CoastWatch survey tides"
    if associated:
        run["fetched_titles"] = {WORD: "CoastWatch guide"}
    data = json.loads(research(Q, needs=[TERM] if TERM in body else [], max_reads=1, rounds=1))
    assert [c["url"] for c in data["citations"]] == ([WORD] if associated else [])


def test_navigation_before_the_main_heading_does_not_establish_identity(run):
    run["pages"][WORD] = "Docs / CoastWatch\n\n# Another project\n\nBayTide can survey tides."
    data = json.loads(research(Q, max_reads=1, rounds=1))
    assert not data["citations"] and data["error"] == "topic_unverified"
