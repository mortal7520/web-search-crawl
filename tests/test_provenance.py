"""Public-source attribution in real research surfaces. Stub only network inputs."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.provenance import declarations
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
MIRROR = "https://news.example.org/story"
MORE = "https://news.example.org/opinion"
PAPER = "https://lab.example.org/paper?version=Az"
RECORD = "https://archive.example.org/study"
HINT = f'<head><link rel="canonical" href="{RECORD}"></head><blockquote cite="{PAPER}">Data</blockquote>'


def simulate(monkeypatch, urls, html, *, blocked=False, quality="", redirect="", claim_text="Reading list"):
    calls = []
    rows = [dict(url=u, title="Result", source="desk") for u in urls]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=rows))

    def read(url, **kwargs):
        assert kwargs["respect_robots"] and url in urls
        calls.append(url)
        if url == MIRROR:
            return Page(url=url, status=200, html=html, links=[MORE],
                        markdown=f"{claim_text} [article]({MORE}).", meta={"final_url": url, "text_quality": quality})
        return Page(url=url, status=451 if blocked and url == PAPER else 200, markdown="A readable report.",
                    meta={"final_url": redirect if url == PAPER and redirect else url})

    monkeypatch.setattr(dr, "fetch", read)
    return calls


def test_cited_source_precedes_unrelated_link_and_never_adds_a_target(monkeypatch):
    calls = simulate(monkeypatch, [MIRROR, MORE, PAPER.lower(), PAPER], HINT)
    data = dr.deep_research("tidal cycle", max_fetch=2, rounds=1)
    assert calls == [MIRROR, PAPER]
    assert data["citations"][1]["discovery"]["declaration"] == "blockquote"
    trace, = data["evidence"]["source_traces"]
    assert trace["from"] == MIRROR and trace["to"] == PAPER and trace["state"] == "matched_url"
    assert "_declarations" not in json.dumps(data) and RECORD not in json.dumps(data)


def test_failed_primary_preserves_an_alternative(monkeypatch):
    calls = simulate(monkeypatch, [MIRROR, PAPER, MORE, RECORD], HINT, blocked=True)
    data = dr.deep_research("tidal cycle", max_fetch=3, rounds=1)
    assert set(calls) == {MIRROR, PAPER, RECORD}
    assert [c["url"] for c in data["citations"]] == [MIRROR, RECORD]
    assert data["failed_fetches"][0]["status"] == 451
    assert [t["state"] for t in data["evidence"]["source_traces"]] == ["unconfirmed", "matched_url"]


def test_redirects_unread_weak_and_disallowed_sources(monkeypatch):
    urls = [MIRROR, MORE, PAPER]
    simulate(monkeypatch, urls, HINT, redirect=RECORD)
    data = dr.deep_research("topic", max_fetch=2, rounds=1)
    trace, = data["evidence"]["source_traces"]
    assert trace["state"] == "redirected" and trace["to"] == RECORD and trace["requested"] == PAPER
    assert dr.deep_research("topic", max_fetch=1, rounds=1)["evidence"]["source_traces"][0]["state"] == "unread"
    calls = simulate(monkeypatch, urls, HINT, quality="low")
    data = dr.deep_research("topic", max_fetch=2, rounds=1)
    assert calls == [MIRROR, MORE] and "source_traces" not in data["evidence"]
    calls = simulate(monkeypatch, urls, HINT)
    data = dr.deep_research("site:news.example.org topic", max_fetch=2, rounds=1)
    assert set(calls) == {MIRROR, MORE} and "source_traces" not in data["evidence"]
    data = dr.deep_research("topic", schema_version=1)
    assert "evidence" not in data and "_declarations" not in json.dumps(data)


@pytest.mark.parametrize("name", ["isBasedOn", "codeRepository"])
def test_jsonld_survives_while_closed_input_order_stays_fixed(monkeypatch, name):
    obj = {"@context": "https://schema.org", "@type": "CreativeWork", name: {"@id": PAPER}}
    html = '<script type="application/ld+json">' + json.dumps(obj) + '</script>'
    urls = [MIRROR, MORE, PAPER]
    simulate(monkeypatch, urls, html)
    doc = json.loads(research("ten tides", sources=urls))
    assert [p["url"] for p in doc["citations"]] == urls
    row, = doc["evidence"]["source_traces"]
    assert row["kind"] == name and row["to"] == PAPER
    assert name in research("ten tides", sources=urls, brief=True)
    assert "_declarations" not in json.dumps(doc)


def test_edition_specific_reference_beats_preferred_display_url(monkeypatch):
    calls = simulate(monkeypatch, [MIRROR, RECORD, MORE], f'<link rel="canonical" href="{RECORD}">',
                     claim_text="Read the tidal measurements in this")
    dr.deep_research("tidal measurements", max_fetch=2, rounds=1)
    assert calls == [MIRROR, MORE]


def test_invalid_metadata_is_inert():
    html = ('<base href="https://other.example/"><link rel="canonical" href="/next">'
            '<meta name="DC.Source" content="ordinary prose"><q cite="http://127.0.0.1/">no</q>'
            '<blockquote cite="https://example.org/?token=abc">no</blockquote>'
            '<script type="application/ld+json">{</script><script type="application/ld+json">'
            '{"@context":"https://other.example","isBasedOn":"https://example.org/abs"}</script>')
    assert not declarations(MIRROR, html)
    assert not declarations(MIRROR, '<link rel="canonical" href="/a"><link rel="canonical" href="/b">')
    assert not declarations(MIRROR, '<link rel="canonical" href="/story"><link rel="canonical" href="/b">')
    assert declarations(MIRROR, '<link rel="CITE-AS" href="/ref">')[0]["key"] == "https://news.example.org/ref"
