"""Research may try a complementary query order within one existing search call."""
from collections import Counter
import importlib

import pytest

from wsc.kernel.models import Page
from wsc.search.providers import ProviderRows

dr = importlib.import_module("wsc.search.deep_research")
QUESTION = "offline vector tiles for RiverChart maps"
ALTERNATE = "RiverChart offline vector tiles for maps"
URL = "https://docs.example.org/maps"


@pytest.fixture
def routes(monkeypatch):
    calls = []

    def ddgs(q, n):
        calls.append(("ddgs", q, n))
        return ProviderRows(state="empty")

    def public(q, n, engine, cancel_event):
        calls.append((engine, q, n))
        return ProviderRows([dict(url=URL, title="RiverChart maps", source="openserp:bing")])

    monkeypatch.setattr(dr, "search_ddgs", ddgs)
    monkeypatch.setattr(dr, "search_openserp", public)
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k: (rows[:top_k], "frozen"))
    return calls


def lookup(q, *, engines=("ddgs", "openserp", "firstparty"), **opts):
    return dr.federated_search(q, engines=engines, cache_ttl=0, limit=opts.pop("limit", 5),
                               _research_pool=opts.pop("research", True), **opts)


@pytest.mark.parametrize("engines", [("ddgs", "openserp"), ("ddgs", "openserp", "firstparty")])
def test_research_keeps_original_and_spends_no_extra_call(routes, engines):
    result = lookup(QUESTION, engines=engines)
    assert Counter(routes) == Counter([("bing", ALTERNATE, 5), ("ddgs", QUESTION, 5)])
    assert result["query"] == QUESTION and result["results"][0]["url"] == URL
    assert result["source_reports"]["openserp"]["query_order"] == "name_first"
    assert "query_order" not in result["source_reports"]["ddgs"]


@pytest.mark.parametrize("q", [
    "RiverChart vector tiles", "vector tiles", "vector RiverChart",
    'tile format "RiverChart maps"', "tiles site:docs.example.org RiverChart",
    "offline tiles RiverChart -archive", "offline tiles RiverChart v3.1",
    "tiles AND RiverChart", "tiles OR RiverChart", "tiles NOT RiverChart",
    "RiverChart vs SeaPort", "offline RiverChart tiles RiverChart",
    "本地离线 RiverChart 地图", "préparer les cartes RiverChart",
    "one two three four five six seven eight nine ten RiverChart",
])
def test_hard_scopes_and_ambiguous_queries_keep_their_order(routes, q, monkeypatch):
    monkeypatch.setattr(dr, "search_github", lambda *a, **kw: [])
    result = lookup(q)
    assert all(call[1] == q for call in routes)
    assert "query_order" not in result["source_reports"]["openserp"]


@pytest.mark.parametrize("options", [
    {"research": False}, {"engines": ("openserp", "firstparty")}, {"skip_sources": ("ddgs",)},
    {"limit": 1},
])
def test_protect_the_only_general_route_and_direct_search(routes, options):
    result = lookup(QUESTION, **options)
    assert ("bing", QUESTION) in [(s, q) for s, q, _ in routes]
    assert "query_order" not in result["source_reports"]["openserp"]


def test_research_round_records_the_variant_not_an_additional_source(routes, monkeypatch):
    real = dr.federated_search
    monkeypatch.setattr(dr, "federated_search", lambda q, **kw: real(
        q, **{**kw, "engines": ("ddgs", "openserp", "firstparty"), "cache_ttl": 0}))
    reads = []

    def read(url, **kwargs):
        assert url == URL and kwargs["respect_robots"]
        reads.append(url)
        return Page(url=url, status=200, markdown="RiverChart maps provide offline vector tiles.")

    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(QUESTION, limit=5, rounds=1, max_reads=1)
    assert data["query"] == data["rounds"][0]["query"] == QUESTION
    assert data["rounds"][0]["source_reports"]["openserp"]["query_order"] == "name_first"
    assert len(routes) == 2 and reads == [URL] and len(data["citations"]) == 1
    assert data["research"]["entailment"] == "unverified_without_model"
