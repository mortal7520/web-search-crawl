"""One full original paragraph may already answer several literal lookups."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URL = "https://manual.example/spec"
OPENING = "The prefix before a postal address describes the district."
RULE = "A prefix and the surrounding text help distinguish several matches."
OTHER = "In a transcript a prefix can describe the speaker."
NEEDS = ["prefix", "several matches"]


def run(monkeypatch, text, needs=NEEDS, *, extra=""):
    sources = {URL: text}
    if extra:
        sources[URL + "-other"] = extra
    calls = []

    def read(url, **opts):
        assert opts["respect_robots"] and opts["exact_url"]
        calls.append(url)
        return Page(url=url, status=200, markdown=sources[url], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    d = json.loads(research("Distinguishing similar passages", sources=list(sources),
                            needs=needs, rounds=1, max_reads=len(sources)))
    assert sorted(calls) == sorted(sources)
    report = d["research"]
    assert all(r["state"] == "cited" for r in report["reads"]["inputs"])
    assert report["entailment"] == "unverified_without_model"
    anchors = {}
    for a in report["anchors"]:
        body = sources[report["artifacts"][a["citation"] - 1]["url"]]
        assert a["anchor_verified"] and body[a["start"]:a["end"]] == a["excerpt"]
        anchors[a["anchor_id"]] = a["excerpt"]
    return {c["term"]: [anchors[k] for k in c["anchors"]] for c in report["criteria"]}, render_brief(d)


@pytest.mark.parametrize("order", [NEEDS, NEEDS[::-1]])
def test_whole_paragraph_is_shared_without_losing_other_sources(monkeypatch, order):
    data, brief = run(monkeypatch, OPENING + "\n\n" + RULE, order, extra=OTHER)
    assert data["prefix"] == [RULE, OTHER, OPENING]
    assert data["several matches"] == [RULE]
    assert "见上文" in brief
    assert brief.count(RULE) == 1 and OTHER in brief


@pytest.mark.parametrize("fragment", [
    "A superprefix cannot resolve several matches.",
    "A prefixless list may have several matches.",
    "[prefix](https://example.org) and several matches.",
    "Use https://example.org/prefix when reading several matches.",
    "# prefix and several matches",
    "> A prefix can help with several matches.",
    "```\nprefix several matches\n```",
    "A prefix" + " is part of this " * 46 + "several matches.",
])
def test_keep_independent_contexts_and_ignore_markup(monkeypatch, fragment):
    data, _ = run(monkeypatch, OPENING + "\n\n" + fragment)
    assert data["prefix"] == [OPENING]


def test_nested_requirement_is_not_an_extra_signal(monkeypatch):
    d, _ = run(monkeypatch, "Docker is supported.\n\nIt also runs without Docker.", ["Docker", "without Docker"])
    assert d["Docker"] == ["Docker is supported."]


def test_preserves_limitations_and_distinct_sections(monkeypatch):
    limits = "A prefix cannot disambiguate several matches by itself."
    last = "No paragraph here discusses line offsets."
    d, _ = run(monkeypatch, "\n\n".join((OPENING, limits, "# Chapter 2", last)), NEEDS + ["line offsets"])
    assert d == {"prefix": [limits, OPENING], "several matches": [limits], "line offsets": [last]}


def test_preface_does_not_override_a_body_hit(monkeypatch):
    d, _ = run(monkeypatch, RULE + "\n\n# Body\n\n" + OPENING)
    assert d["prefix"] == [OPENING]


@pytest.mark.parametrize("reverse", [False, True])
def test_prefer_more_checks_together_then_document_order(monkeypatch, reverse):
    needs = [*NEEDS, "page boundary", "literal quote"]
    richest = "A prefix and literal quote can cross a page boundary."
    if reverse:
        needs.reverse()
    d, _ = run(monkeypatch, "\n\n".join((OPENING, RULE, richest)), needs)
    assert d["prefix"] == [richest, OPENING]
    assert d["page boundary"] == d["literal quote"] == [richest]


def test_same_number_of_checks_keeps_the_first_occurrence(monkeypatch):
    later = "A prefix is separated by a page boundary."
    d, _ = run(monkeypatch, RULE + "\n\n" + later, [*NEEDS, "page boundary"])
    assert d["prefix"] == [RULE]


def test_third_owner_cannot_count_nested_checks_twice(monkeypatch):
    original = "Docker uses a registry."
    later = "Linux runs without Docker."
    d, _ = run(monkeypatch, original + "\n\n" + later, ["Docker", "registry", "Linux", "without Docker"])
    assert d["Docker"] == [original]
    assert d["without Docker"] == d["Linux"] == [later]


def test_earlier_of_two_equally_rich_alternatives(monkeypatch):
    later = "A prefix is separated by a page boundary."
    d, _ = run(monkeypatch, "\n\n".join((OPENING, RULE, later)), ["page boundary", *NEEDS])
    assert d["prefix"] == [RULE, OPENING]


def test_short_phrase_is_a_separate_check_when_the_other_word_only_looks_similar(monkeypatch):
    first = "The front port is disabled."
    later = "An export over TLS uses the secure port."
    d, _ = run(monkeypatch, first + "\n\n" + later, ["port", "export", "TLS"])
    assert d["port"] == [later, first]
    assert d["export"] == d["TLS"] == [later]
