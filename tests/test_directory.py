"""Network substitutes only. Exercise the ordinary research and direct search paths."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import directory
from wsc.search.brief import render_brief
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
INDEX = "https://docs.python.org/3/contents.html"
DOC = "https://docs.python.org/3/library/pathlib.html"
QUERY = "site:docs.python.org pathlib glob"


@pytest.fixture
def route(monkeypatch):
    calls = []
    page = Page(url=INDEX, status=200, meta={"final_url": INDEX}, html="""
      <div role=main>
        <a href="library/pathlib.html">Path objects</a>
        <a href="library/pathlib.html#glob">Comparing glob</a>
        <a href="//evil.example/pathlib.html">pathlib glob</a>
        <a href="../2/pathlib.html">pathlib glob</a>
        <a href="/2/library/pathlib.html">pathlib glob</a>
        <a href="library/x.html?next=test">pathlib glob</a>
      </div>""")

    def read(url, **kw):
        calls.append((url, kw))
        if url == INDEX or url.endswith("/search-index.json"):
            return page
        return Page(url=url, status=200, title="Path objects", meta={"final_url": url},
                    markdown="The pathlib module supports glob on paths.")

    monkeypatch.setattr(directory, "fetch", read)
    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "available_tier0_providers", lambda: [])
    for name in ("ddgs", "mcporter", "openserp", "tailnet_searxng", "github", "arxiv"):
        monkeypatch.setattr(dr, "search_" + name, lambda *a, **kw: [])
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k: (rows[:top_k], "test"))
    return page, calls


def test_live_interface_with_no_generic_results(route):
    _, calls = route
    data = json.loads(research(QUERY))
    assert [url for url, _ in calls] == [INDEX, DOC]
    assert all(kw["respect_robots"] for _, kw in calls)
    assert calls[0][1]["exact_url"] and not calls[0][1]["archive"]
    c, = data["citations"]
    assert c["url"] == DOC and c["discovery"]["entry"] == "Comparing glob"
    assert INDEX in render_brief(data) and data["rounds"][0]["directory_status"] == "matched"


@pytest.mark.parametrize("q", ["Python 3.11 asyncio", "Python v2 subprocess", "site:docs.python.org/2 glob",
                               "Python SQLite glob", "site:other.example Python asyncio", "Python -glob",
                               "Python filetype:pdf", 'Python "pattern"', "MDN OR SQLite", "site:docs.python.org API"])
def test_filters(q):
    assert directory.select_index(q) is None


def test_scope_and_budget(route):
    _, calls = route
    dr.deep_research(QUERY, max_fetch=0)
    dr.deep_research(QUERY, schema_version=1)
    dr.deep_research(QUERY, target="pathlib")
    dr.federated_search(QUERY, engines=("ddgs",))
    dr.deep_research(QUERY, sources=[DOC])
    assert [u for u, _ in calls] == [DOC]


def test_bad_index_keeps_other_sources(route, monkeypatch):
    page, _ = route
    page.meta["final_url"] = "https://other.example/contents.html"
    assert not dr.federated_search(QUERY)["results"]
    page.meta["final_url"] = INDEX
    page.html = '<base href="https://other.example">' + page.html
    monkeypatch.setattr(dr, "search_ddgs", lambda *_: [{"url": DOC}])
    result = dr.federated_search(QUERY)
    assert result["directory_status"] == "no_usable_match"
    assert result["results"][0]["url"] == DOC and "directory" not in result["results"][0]


def test_fused_citation_has_index_but_failed_page_is_not_evidence(route, monkeypatch):
    monkeypatch.setattr(dr, "search_ddgs", lambda *_: [{"url": DOC, "snippet": "another description"}])
    assert dr.federated_search(QUERY)["results"][0]["directory"] == INDEX
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=403, error="denied"))
    result = dr.deep_research(QUERY)
    assert not result["citations"] and result["failed_fetches"][0]["url"] == DOC


def test_json_catalogue(route):
    page, _ = route
    page.meta["final_url"] = "https://developer.mozilla.org/en-US/search-index.json"
    path = "/en-US/docs/Web/API/Intersection_Observer_API"
    page.markdown = json.dumps([{"url": p, "title": "Intersection Observer API"}
                                for p in (path, "/en-US/docs/../settings", "/login", "//evil.example")])
    hit, = dr.federated_search("MDN Intersection Observer API")["results"]
    assert hit["url"] == "https://developer.mozilla.org" + path
    page.markdown = "["
    assert dr.federated_search("MDN Intersection Observer API")["directory_status"] == "no_usable_match"


def test_dotted_modules_keep_their_own_page(route):
    page, _ = route
    page.html = '<div role="main">' + "".join(
        f'<a href="{path}">Mapping</a>' for path in [
            "library/collections.abc.html#other", "/3/library/collections.abc.html",
            "library/./collections.abc.html", "/2/library/collections.abc.html",
            "/3/../2/library/collections.abc.html", "./library/collections.abc.html",
            "library/collections.abc.html?download", "library/collections.abc.html.exe",
        ]) + "</div>"
    hit, = dr.federated_search("site:docs.python.org collections.abc")["results"]
    assert hit["url"] == "https://docs.python.org/3/library/collections.abc.html"


def test_strong_lead_survives_rerank_cutoff_only_on_requested_site(route, monkeypatch):
    other = "https://docs.python.org/3/library/glob.html"
    monkeypatch.setattr(dr, "search_ddgs", lambda *_: [{"url": other}])

    def choose_other(q, rows, top_k):
        return [r for r in rows if r["url"] == other][:top_k], "fixture"

    monkeypatch.setattr(dr, "rerank", choose_other)
    for q, expected in [(QUERY, DOC), ("Python pathlib glob", other),
                        ("site:docs.python.org comparing obscure", other)]:
        hit, = dr.federated_search(q, limit=1)["results"]
        assert hit["url"] == expected


def test_open_question_preserves_first_result_and_one_exact_module(route, monkeypatch):
    first = "https://one.example/guide"
    second = "https://two.example/guide"
    monkeypatch.setattr(dr, "search_ddgs", lambda *_: [{"url": first}, {"url": second}])
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k:
                        ([{"url": first}, {"url": second}][:top_k], "fixture"))
    for q, expected in [("Python pathlib 是怎么匹配文件的？", DOC), ("Python comparing glob", second)]:
        hits = dr.federated_search(q, limit=2)["results"]
        assert [h["url"] for h in hits] == [first, expected]
    result = dr.deep_research("Python pathlib 是怎么匹配文件的？", rounds=1, limit=2, max_fetch=2)
    assert [c["url"] for c in result["citations"]] == [first, DOC]
    assert result["citations"][1]["discovery"]["directory"] == INDEX
