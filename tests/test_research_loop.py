"""End-to-end research with the network and external ranker replaced."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.fusion import fuse_and_deduplicate

dr = importlib.import_module("wsc.search.deep_research")
PORT = "https://github.com/team/Port"
UPSTREAM = "https://github.com/lang/Map"
OTHER = "https://github.com/maps/Map"
TEXT = "x" * 6600 + "\nPort translates [Map](" + UPSTREAM + ") to another language."


@pytest.fixture
def sources(monkeypatch):
    queries, reads = [], []

    def search(platform, q, limit):
        assert platform == "github"
        queries.append(q)
        urls = [OTHER, UPSTREAM] if q == "Map in:name" else [PORT]
        return [{"url": u, "title": u.split("/")[-1], "source": "gh_cli"} for u in urls[:limit]]

    def read(url, **kw):
        assert kw["respect_robots"] and kw["engine"] == "http"
        reads.append(url)
        return Page(url=url, status=200, markdown=TEXT if url == PORT else "Library",
                    links=[OTHER + "-extra", UPSTREAM, "https://unrequested.invalid"] if url == PORT else [],
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "search_platform_cli", search)
    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "rerank", lambda q, rows, **kw: (rows, "test"))
    return queries, reads


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_relationship_outside_preview_beats_an_unrelated_namesake(sources, surface, capsys):
    if surface == "cli":
        from wsc.surfaces.cli import main
        assert main(["research", "fast updates", "--target", "Map", "--platform", "github"]) == 0
        r = json.loads(capsys.readouterr().out)
    else:
        from wsc.surfaces.mcp_search import research
        r = json.loads(research("fast updates", platform="github", target="Map"))
    assert sources == (["Map fast updates", "Map in:name"], [PORT, UPSTREAM])
    assert len(r["fetched"][0]["markdown"]) == 6000
    e = r["evidence"]
    assert e["direct"] == [{"url": UPSTREAM, "basis": "repository_name"}]
    assert e["unread"] == [OTHER] and "identity_unverified" in e["gaps"]
    assert e["stop"] == "name_matched"
    proof, = e["discoveries"]
    assert proof["from"] == PORT and proof["to"] == UPSTREAM and proof["basis"] == "page_link"
    assert proof["start"] > 6000 and proof["excerpt"] == TEXT[proof["start"]:proof["end"]]
    assert "translates" in proof["excerpt"]


def test_explicit_owner_rejects_namesakes_and_absent_evidence(sources):
    r = dr.deep_research("fast updates", platform="github", target="lang/Map")
    assert r["ok"] and r["evidence"]["direct"][0]["url"] == UPSTREAM
    assert "identity_unverified" not in r["evidence"]["gaps"]
    r = dr.deep_research("fast updates", platform="github", target="absent/Map", rounds=1)
    assert not r["ok"] and r["error"] == "target_not_found" and not r["evidence"]["discoveries"]


def test_no_extra_round_when_budget_or_scope_disallows_it(sources):
    opts = dict(platform="github", target="Map")
    assert not dr.deep_research("fast updates", schema_version=1, **opts)["ok"]
    assert not dr.deep_research("site:other.example topic", **opts)["ok"]
    assert not dr.deep_research("1706.03762v1", **opts)["ok"]
    assert not dr.deep_research("1706.03762v1", max_fetch=0)["ok"]
    assert not dr.deep_research("fast updates", max_fetch=0, **opts)["ok"]
    assert not dr.deep_research("site:github.com fast updates", **opts)["ok"]
    assert sources == (["Map fast updates", "Map site:github.com fast updates"], [PORT])


def test_no_link_claim_when_second_read_is_out_of_scope(sources, monkeypatch):
    read = dr.fetch

    def redirected(url, **kw):
        page = read(url, **kw)
        if url == UPSTREAM:
            page.meta["final_url"] = "https://github.com.invalid/lang/Map"
        return page

    monkeypatch.setattr(dr, "fetch", redirected)
    r = dr.deep_research("fast updates", platform="github", target="Map")
    assert not r["ok"] and r["failed_fetches"][0]["error"] == "off_site"
    assert not r["evidence"]["discoveries"] and not r["evidence"]["direct"]


@pytest.mark.parametrize("suffixes", [("?v=1", "?v=2"), ("?clip=AbC", "?clip=abc"), ("", "/"), ("/a", "/b")])
def test_shared_summary_never_erases_an_unread_source(monkeypatch, suffixes):
    urls = ["https://example.org/item" + tail for tail in suffixes]
    rows = [dict(url=u, title="Record", snippet="A shared summary of the collection.",
                 also_seen_at=["https://invalid.example"], sources=["untrusted"]) for u in urls]
    pool = fuse_and_deduplicate(rows)
    assert len(pool) == (1 if suffixes == ("/a", "/b") else 2)
    assert all("sources" not in row for row in pool)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": pool})
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="Original " + u))
    first = dr.deep_research("Record", max_fetch=1, rounds=1)
    assert first["evidence"]["unread"] == urls[1:]
    both = dr.deep_research("Record", max_fetch=1, rounds=2)
    assert [c["url"] for c in both["citations"]] == urls


@pytest.mark.parametrize("revision", ["A", "a"])
def test_ordinary_question_replans_from_body_within_one_round(monkeypatch, revision):
    urls = ["https://news.example/report", "https://news.example/opinion",
            "https://archive.example/data?v=A", "https://archive.example/data?v=a"]
    rows = [dict(url=u, source="index") for u in urls]
    cited = urls[2 if revision == "A" else 3]
    logo = "[![Publisher](https://news.example/logo)](" + urls[1] + ")\n"
    source = logo + "摘要" * 3200 + "\n[原始观测](" + cited + ")，仅适用于低潮。"
    calls = []

    def read(url, **kw):
        assert kw["respect_robots"]
        calls.append(url)
        if url == urls[0]:
            return Page(url=url, status=200, markdown=source, links=[urls[1], cited])
        return Page(url=url, status=200, markdown="数据", body_sha="record")

    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=rows))
    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research("潮位校订", max_fetch=2, rounds=1)
    assert calls == [urls[0], cited]
    entry = result["citations"][1]
    assert entry["discovery"]["rank"] == urls.index(cited) + 1
    assert entry["discovery"]["linked_from"] == urls[0] and entry["archive_ref"] == "record"
    proof, = result["evidence"]["discoveries"]
    assert proof["start"] > 6000 and proof["to"] == cited
    assert "仅适用于低潮" in proof["excerpt"] == source[proof["start"]:proof["end"]]


@pytest.mark.parametrize("first,last", [(200, 200), (403, 200), (403, 451)])
def test_failed_reads_cannot_steer_or_certify_the_next_source(monkeypatch, first, last):
    urls = ["https://news.example/a", "https://news.example/b", "https://station.example/obs"]
    rows = [dict(url=u, source="news" if i < 2 else "station") for i, u in enumerate(urls)]

    def read(url, **kw):
        if url == urls[0]:
            return Page(url=url, status=first, markdown=urls[1], links=[urls[1]], meta={"text_quality": "low"})
        return Page(url=url, status=last, markdown="观测记录")

    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=rows))
    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research("港口复测", max_fetch=2, rounds=1)
    assert [p["url"] for p in result["fetched"]] == [urls[0], urls[2]]
    assert [c["url"] for c in result["citations"]] == ([urls[2]] if last == 200 else [])
    assert len(result["failed_fetches"]) == (1 if last == 200 else 2)
    assert not result["evidence"]["discoveries"]


def test_filters_and_tracking_only_urls(sources):
    options = dict(platform="github", target="Map")
    assert not dr.deep_research("python -legacy", **options)["ok"]
    assert not dr.deep_research("python", platform="github", target="owner/Map/")["ok"]
    assert sources == (["Map python -legacy"], [PORT])
    rows = [dict(url=PORT + suffix, title="Item", snippet="An identical long summary.")
            for suffix in ("", "?utm_source=daily")]
    assert fuse_and_deduplicate(rows)[0]["also_seen_at"] == [rows[1]["url"]]


def test_reference_to_final_landing_is_locatable(monkeypatch):
    urls = ["https://news.example/report", "https://data.example/redirect"]
    final = "https://data.example/latest"
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=[dict(url=u) for u in urls]))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: (
        Page(url=u, status=200, markdown="See " + final, links=[final]) if u == urls[0]
        else Page(url=u, status=200, markdown="Data", meta={"final_url": final})))
    result = dr.deep_research("field notes", rounds=1)
    link, = result["evidence"]["discoveries"]
    assert link["input_url"] == urls[1] and link["to"] == final and link["from"] == urls[0]
