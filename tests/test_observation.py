"""Offline end-to-end tests. Replace only the upstream search and transport."""
import importlib

import pytest

from wsc.kernel.models import Page
from wsc.search.fusion import fuse_and_deduplicate

dr = importlib.import_module("wsc.search.deep_research")
VERSION = "1706.03762v1"
LOCATOR = "https://arxiv.org/abs/" + VERSION


@pytest.mark.parametrize("failure", ["", "spoof", "history", "redirect", "blocked", "low", "missing"])
@pytest.mark.parametrize("question", ["arXiv:" + VERSION, "帮我找 arXiv:1706.03762 的第 1 版"])
def test_exact_version_requires_own_page_identity(monkeypatch, failure, question):
    calls = []

    def read(url, **kw):
        calls.append(url)
        assert kw["respect_robots"] and kw["engine"] == "http"
        landing = {"spoof": url.replace(".org/", ".org.other.test/"), "redirect": url[:-2]}.get(failure, url)
        meta = {} if failure == "missing" else {"final_url": landing}
        if failure == "low":
            meta["text_quality"] = "low"
        content = "history " + VERSION + "\n**arXiv:" + (VERSION[:-1] + "7" if failure == "history" else VERSION) + "**"
        return Page(url=url, title=f"[{VERSION}] Example", markdown=content, meta=meta,
                    status=451 if failure == "blocked" else 200)

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "search_platform_cli", lambda *a: pytest.fail("unexpected API call"))
    result = dr.federated_search(VERSION, platform="arxiv")
    assert result["count"] == int(not failure)
    assert result["ok"] == (not failure)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("unexpected broad search"))
    dossier = dr.deep_research(question, rounds=3)
    assert dossier["ok"] == (not failure)
    assert len(dossier["citations"]) == int(not failure)
    evidence = dossier["evidence"]
    if failure:
        assert "version_unverified" in evidence["gaps"] and dossier["failed_fetches"]
    else:
        assert evidence["direct"] == [{"url": LOCATOR, "basis": "verified_version"}]
        assert evidence["stop"] == "version_verified"
    empty = dr.deep_research(VERSION, max_fetch=0)
    assert not empty["citations"] and empty["evidence"]["stop"] == "no_fetch_budget"
    assert calls == [LOCATOR, LOCATOR]


def test_scope_and_disabled_search_cannot_be_overridden_by_a_version(monkeypatch):
    monkeypatch.setattr(dr, "fetch", lambda *a, **kw: pytest.fail("unexpected read"))
    monkeypatch.setattr(dr, "is_module_enabled", lambda _: False)
    assert not dr.deep_research(VERSION)["ok"]
    assert not dr.federated_search(VERSION, platform="arxiv")["ok"]
    for q in (VERSION + " review", "site:example.org " + VERSION, "1706.03762", "1713.03762v1"):
        assert not dr.arxiv_version(q)


@pytest.mark.parametrize("mode", ["tracker", "other", "distinct", "weak"])
def test_count_only_surviving_rows_and_preserve_unrelated_versions(mode):
    rows = []
    for host in ["one", "two"]:
        for n in range(2):
            url = f"https://{host}.example.org/{n}?v=AbC"
            if mode == "tracker":
                url = url.replace("two.", "one.") + ("&utm_source=x" if host == "two" else "")
            text = "Public source records with detailed references and photographic reproductions."
            if mode == "distinct":
                text += " Approved." if host == "one" else " Not approved."
            rows.append(dict(url=url, title=f"Record {n}", snippet="" if mode == "weak" else text, source=host))
    pool = fuse_and_deduplicate(rows)
    assert len(pool) == (4 if mode in {"distinct", "weak"} else 2)
    assert {u for row in pool for u in [row["url"], *row.get("also_seen_at", [])]} == {r["url"] for r in rows}


def test_link_guides_second_read_only_among_existing_in_scope_candidates(monkeypatch):
    urls = [f"https://example.org/{name}" for name in ("story", "noise", "original")]
    hits = [{"url": url, "source": "index"} for url in urls]
    unknown = "https://example.org/not-in-search"
    blocked = "https://example.org.invalid/original"
    calls = []

    def read(url, **kw):
        calls.append(url)
        assert kw["respect_robots"]
        return Page(url=url, status=200, markdown="Readable", links=[unknown, blocked, urls[-1]] if url == urls[0] else [])

    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": [*hits, {"url": blocked}]})
    monkeypatch.setattr(dr, "fetch", read)
    dossier = dr.deep_research("site:example.org topic", max_fetch=1)
    assert calls == [urls[0], urls[-1]]
    assert dossier["citations"][1]["discovery"]["linked_from"] == urls[0]
    assert dossier["evidence"]["related"] == [{"from": urls[0], "to": urls[-1], "basis": "page_link"}]
    assert dossier["evidence"]["unread"] == [urls[1]]


def test_title_and_provider_leads_are_not_verified_identity(monkeypatch):
    urls = [f"https://example.org/{n}" for n in range(4)]
    hits = [dict(url=u, source="new" if i == 3 else "same", title="Salsa" if i == 2 else "")
            for i, u in enumerate(urls)]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": hits})
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, title="Unrelated", markdown="Sample", status=200))
    dossier = dr.deep_research("Salsa", max_fetch=2, rounds=1)
    assert [c["url"] for c in dossier["citations"]] == urls[2:]
    assert dossier["citations"][1]["discovery"]["reason"] == "additional_provider"
    assert not dossier["evidence"]["direct"] and "title_unconfirmed" in dossier["evidence"]["gaps"]
    v1 = dr.deep_research("Salsa", max_fetch=2, schema_version=1)
    assert [p["url"] for p in v1["fetched"]] == urls[:2]
    assert "evidence" not in v1


def test_failed_representative_leaves_a_route_to_the_other_source(monkeypatch):
    urls = ["https://example.org/a", "https://example.org/b"]
    pool = fuse_and_deduplicate([dict(url=u, title="Document", snippet="The same summary of two public copies.",
                                      also_seen_at=["https://untrusted.invalid"]) for u in urls])
    assert pool[0]["also_seen_at"] == urls[1:]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": pool})
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=404 if u == urls[0] else 200, markdown="body"))
    result = dr.deep_research("Document", max_fetch=1)
    assert [p["url"] for p in result["fetched"]] == urls
    assert result["citations"][0]["discovery"]["alternative_to"] == urls[0]
    assert result["citations"][0]["url"] == urls[1]


def test_title_only_grouping_retains_paths_and_keeps_query_and_publisher_boundaries():
    urls = ["https://example.org/a", "https://example.org/b", "https://example.net/b",
            "https://example.org/a?v=X", "https://example.org/a?v=x"]
    rows = [dict(title="Record", url=url) for url in urls]
    assert len(fuse_and_deduplicate(rows)) == len(urls)
    pool = fuse_and_deduplicate({"one": rows, "two": rows})
    assert [r["url"] for r in pool] == [urls[0], *urls[2:]]
    assert pool[0]["also_seen_at"] == [urls[1]]
