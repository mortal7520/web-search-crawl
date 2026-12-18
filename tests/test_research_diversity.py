"""New search channels should not turn a broad term into the deciding read."""
import importlib

import pytest

from wsc.kernel.models import Page
from wsc.search.fusion import fuse_and_deduplicate

dr = importlib.import_module("wsc.search.deep_research")
A, B, C = ("https://guide.example/start", "https://guide.example/format", "https://index.example/dictionary")
TOPIC = "HLS playlist media sequence"


def collect(monkeypatch, *, second="Playlist", third="HLS media playlist sequence rules",
            same=False, link=False, purpose="locate", explicit=False, reads=2, preview="", second_preview="", deeper=False,
            body="An HLS playlist lists stream segments."):
    guide = [{"url": A, "title": "HLS playlist basics", "source": "guide"},
             {"url": B, "title": third, "source": "guide", "snippet": preview}]
    other = {"url": C, "title": second, "source": "dictionary", "snippet": second_preview}
    extra = "https://guide.example/older"
    if deeper:
        guide.insert(1, {"url": extra, "title": "Playlist glossary", "source": "guide"})
    pools = {"guide": [guide[0], dict(other, source="guide"), guide[1]]} if same else {
        "guide": guide, "dictionary": [other]}
    hits = fuse_and_deduplicate(pools)
    assert [h["url"] for h in hits] == ([A, C, extra, B] if deeper else [A, C, B])

    def read(u, **opts):
        assert opts["respect_robots"]
        return Page(url=u, status=200, markdown=body if u == A else "Unrelated material.",
                    links=[C] if u == A and link else [])

    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: {"ok": True, "results": hits})
    monkeypatch.setattr(dr, "fetch", read)
    r = dr.deep_research(TOPIC, rounds=1, max_fetch=reads, max_reads=reads, purpose=purpose,
                         sources=[A, C, B] if explicit else None)["research"]
    assert not r["findings"] and r["entailment"] == "unverified_without_model"
    return [(x["input_url"], x["reason"]) for x in r["reads"]["attempts"]]


@pytest.mark.parametrize("purpose", ["locate", "discover"])
def test_fusion_does_not_make_a_generic_new_channel_compulsory(monkeypatch, purpose):
    assert collect(monkeypatch, purpose=purpose) == [(A, "rank"), (B, "topic_title")]


@pytest.mark.parametrize("case", [
    {"second": "HLS playlist media sequence requirements"},
    {"second": "HLS playlist"},
    {"third": "Media links", "preview": "HLS media playlist sequence rules"},
    {"third": "HLS media sequence"},
    {"second": ""},
    {"same": True},
    {"link": True},
    {"body": "Only a glossary."},
    {"explicit": True},
])
def test_original_order_and_stronger_witnesses_survive(monkeypatch, case):
    assert [url for url, _ in collect(monkeypatch, **case)] == [A, C]


@pytest.mark.parametrize("extra", [
    {"second": "Pistes de lecture en continu"},
    {"second": "再生リストの規則"},
    {"second": "", "second_preview": "Playlist"},
    {"second": "Видеоряд"},
])
def test_another_language_or_missing_title_is_not_a_generic_match(monkeypatch, extra):
    assert [url for url, _ in collect(monkeypatch, **extra)] == [A, C]


def test_discovery_keeps_host_diversity_for_a_single_search_channel(monkeypatch):
    reads = collect(monkeypatch, purpose="discover", same=True)
    assert reads == [(A, "rank"), (C, "unread_host")]


def test_a_distant_matching_title_cannot_jump_the_queue(monkeypatch):
    assert [url for url, _ in collect(monkeypatch, deeper=True)] == [A, C]


def test_a_new_channel_can_be_the_useful_one(monkeypatch):
    useful = "HLS playlist media sequence rules"
    assert [url for url, _ in collect(monkeypatch, second=useful, third="Playlist")] == [A, C]
    assert [url for url, _ in collect(monkeypatch, reads=1)] == [A]
