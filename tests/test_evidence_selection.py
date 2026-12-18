"""A single page of evidence is a weak prior. Compare the actual ranked alternative."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
Q = "site:example.org estuary sediment uncertainty calibration"
URLS = [f"https://{name}.example.org/data" for name in ("a", "b", "c", "d")]


@pytest.fixture
def catalog(monkeypatch):
    hits = [dict(url=url, title=title, source="capture") for url, title in zip(
        URLS, ("Estuary sediment", "Sediment archives", "Estuary", "Estuary sediment notes"), strict=True)]
    hits[-1]["snippet"] = "Measuring uncertainty in this estuary sediment dataset requires field observations."
    texts = ["Estuary sediment surveys began in spring.", "Estuary sediment records in the archive.",
             "A regional overview.", "Estuary sediment uncertainty is measured in field trials."]
    pages = {url: Page(url=url, status=200, markdown=text) for url, text in zip(URLS, texts, strict=True)}
    calls = []

    def read(url, **kwargs):
        assert kwargs["respect_robots"] and url in pages
        calls.append(url)
        return pages[url]

    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": hits})
    monkeypatch.setattr(dr, "fetch", read)
    return hits, pages, calls


@pytest.mark.parametrize("entry", ("cli", "mcp"))
def test_last_read_can_reach_a_missing_condition(catalog, capsys, entry):
    _, _, calls = catalog
    if entry == "cli":
        assert main(["research", Q, "--rounds", "1", "--max-reads", "2", "--cognition", "off"]) == 0
        result = json.loads(capsys.readouterr().out)
    else:
        result = json.loads(research(Q, rounds=1, max_reads=2))
    assert calls == [URLS[0], URLS[-1]]
    assert result["citations"][-1]["discovery"]["reason"] == "uncovered_terms"
    assert result["evidence"]["coverage"]["checks"] == [
        dict(input_url=URLS[-1], sought=["uncertainty"], found=["uncertainty"])]
    assert URLS[1] in result["evidence"]["unread"]


@pytest.mark.parametrize("guard", (
    "one_cue", "drops_context", "title_only", "unrelated", "distinct", "linked", "outside", "no_bridge",
))
def test_no_override_of_a_ranked_or_explicit_lead(catalog, guard):
    hits, pages, calls = catalog
    if guard == "one_cue":
        pages[URLS[0]].markdown = "Study on sediment."
    elif guard == "drops_context":
        pages[URLS[0]].markdown = "Estuary sediment calibration is under discussion."
        hits[1]["title"] = "Sediment calibration"
    elif guard == "no_bridge":
        hits[-1]["snippet"] = "Uncertainty is not yet measured in any of the sample sheets."
    elif guard == "title_only":
        hits[-1].update(title="Estuary sediment uncertainty", snippet="")
    elif guard == "unrelated":
        hits[-1]["title"] = "Unrelated announcement"
    elif guard == "distinct":
        hits[1]["title"] = "Sediment calibration"
    elif guard == "linked":
        pages[URLS[0]].links = [URLS[1]]
    else:
        hits[-1]["url"] = "https://example.org.invalid/dataset"
    research(Q, rounds=1, max_reads=2)
    assert calls == URLS[:2]


def test_a_promising_preview_can_still_be_wrong(catalog):
    _, pages, calls = catalog
    pages[URLS[-1]].markdown = "This public edition has no measurements."
    result = json.loads(research(Q, rounds=1, max_reads=2))
    assert calls == [URLS[0], URLS[-1]]
    assert result["evidence"]["coverage"]["checks"][0]["found"] == []


def test_a_stronger_but_unanchored_preview_does_not_hide_a_valid_choice(catalog):
    hits, _, calls = catalog
    hits[2].update(title="Estuary sediment uncertainty calibration")
    research(Q, rounds=1, max_reads=2)
    assert calls == [URLS[0], URLS[-1]]


def test_request_limit_and_read_failure_are_final(catalog):
    _, pages, calls = catalog
    pages[URLS[-1]].status = 403
    result = json.loads(research(Q, rounds=1, max_reads=2))
    assert calls == [URLS[0], URLS[-1]]
    assert result["failed_fetches"] and result["evidence"]["coverage"]["checks"][0]["found"] == []
    assert [c["url"] for c in result["citations"]] == URLS[:1]


@pytest.mark.parametrize("route", ["additional_provider", "topic_title", "no_hints"])
def test_preview_cannot_displace_a_reserved_provider_or_exact_heading(catalog, route):
    hits, _, calls = catalog
    if route == "no_hints":
        hits[1]["title"] = "Local archive"
    else:
        hits[2]["source"] = "independent"
    if route == "topic_title":
        hits[1]["title"] = "Estuary sediment uncertainty calibration"
    result = json.loads(research(Q, rounds=1, max_reads=2))
    assert calls == [URLS[0], URLS[2] if route == "additional_provider" else URLS[1]]
    assert result["citations"][1]["discovery"].get("reason") == (None if route == "no_hints" else route)


def test_counterevidence_is_worth_reading_but_is_not_an_automatic_conclusion(catalog):
    hits, pages, calls = catalog
    hits[-1]["snippet"] = "Estuary sediment uncertainty is not yet measured in the winter season."
    pages[URLS[-1]].markdown = "The estuary sediment report does not include winter uncertainty."
    result = json.loads(research(Q, rounds=1, max_reads=2))
    assert calls == [URLS[0], URLS[-1]]
    assert result["evidence"]["coverage"]["checks"][0]["found"] == ["uncertainty"]
    assert result["research"]["entailment"] == "unverified_without_model"
    assert not result["research"]["claims"]
