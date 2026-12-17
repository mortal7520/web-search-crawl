"""Offline coverage for correlated engines, retrieval lineage and fixed budgets."""
import importlib
import threading

import pytest

from wsc.kernel.models import Page
from wsc.search.fusion import preserve_title

dr = importlib.import_module("wsc.search.deep_research")
TITLE = "原始记录"
SOURCE = "https://publisher.example.org/doc"


@pytest.mark.parametrize("mode", ["repeat", "revision", "short", "error", "noise", "new_title", "negation"])
def test_last_read_uses_body_not_provider_votes(monkeypatch, mode):
    a, b, c = [f"https://{host}.example.org/report" for host in ("local", "mirror", "survey")]
    title = "Marsh nesting survey"
    text = "The marsh nesting survey recorded 114 pairs of birds at the eastern shore."
    other = "A marsh nesting survey excluded flooded areas and revised the count to 91."
    hints = {"revision": text.replace("114", "115"), "short": title, "negation": text.replace("recorded", "did not record")}
    hits = [dict(url=a, title=title, source="first"),
            dict(url=b, title=title if mode != "new_title" else title+" update", source="second",
                 snippet=hints.get(mode, text)),
            dict(url=c, title=title, source="first", snippet=other if mode != "noise" else "not relevant")]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=hits))

    def read(url, **kw):
        if mode == "error" and url == a:
            return Page(url=url, status=451, error="robots")
        return Page(url=url, status=200, markdown=other if url == c else text, meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research("marsh nesting survey", max_fetch=2, rounds=1)
    assert [p["input_url"] for p in result["fetched"]] == [a, c if mode == "repeat" else b]
    if mode == "repeat":
        from wsc.search.brief import render_brief
        assert b in result["evidence"]["unread"] and "未读页仍可能有修订" in render_brief(result)


@pytest.mark.parametrize("mode", ["match", "other_version", "copy", "lookalike", "unrelated", "exact_title"])
def test_late_shared_citation_selects_only_exact_candidate(monkeypatch, mode):
    urls = [f"https://news.example.org/r/{n}" for n in range(3)]
    url = "https://arxiv.org/abs/2305.01234v1"
    if mode == "lookalike":
        url = url.replace("arxiv.org", "arxiv.org.fake")
    title = "marsh nesting survey"
    hits = [dict(url=u, title=title + " findings", source="single") for u in urls+[url]]
    if mode == "unrelated":
        hits[-1]["title"] = "noise"
    if mode == "exact_title":
        hits[2]["title"] = title
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=hits))

    def read(u, **opts):
        text = "Survey, see arXiv:2305.01234v1"
        if u == urls[1] and mode != "copy":
            text = ("Survey.\n" * 13500 + "Report [paper](https://arxiv.org/abs/2305.01234v1)")
            if mode == "other_version":
                text = text.replace("v1", "v2")
        return Page(url=u, status=200, markdown=text, meta={"final_url": u})

    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research(title, max_fetch=3, rounds=1)
    if mode == "exact_title":
        assert result["fetched"][0]["input_url"] == urls[2]
        return
    assert result["fetched"][-1]["input_url"] == (url if mode == "match" else urls[2])
    if mode == "match":
        assert result["citations"][-1]["discovery"]["reason"] == "shared_reference"


def test_overlapping_votes_give_pending_source_a_chance(monkeypatch):
    # Let the publisher answer only after both other batches reached the collector.
    ready = threading.Event()
    fuse = dr.fuse_and_deduplicate

    def mark(rows):
        if len(rows) == 2:
            ready.set()
        return fuse(rows)

    def publisher(q, limit):
        if ready.wait(2):
            return [{"title": q, "url": SOURCE, "source": "publisher"}]
        return []

    def mirrors(fragment):
        return lambda q, n: [{"title": str(i), "url": f"https://m.example.org/{i}#{fragment}"} for i in range(2)]

    monkeypatch.setattr(dr, "fuse_and_deduplicate", mark)
    monkeypatch.setattr(dr, "available_tier0_providers", lambda: [
        ("A", mirrors("first")), ("B", mirrors("last")), ("publisher", publisher),
    ])
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k: (rows[:top_k], "controlled"))
    monkeypatch.setattr(dr, "_OVERLAP_GRACE_SEC", 2)
    result = dr.federated_search(TITLE, engines=("tier0",), limit=2)
    assert result["pending_sources"] == [] and result["stop_reason"] == "complete"
    assert result["results"][0]["url"].startswith("https://m.example.org/")
    assert result["results"][1]["url"] == SOURCE
    assert result["results"][1]["selection_reason"] == "exact_title"


@pytest.mark.parametrize("overlap", [True, False])
def test_bounded_collection_and_unfinished_sources(monkeypatch, overlap):
    cancelled = threading.Event()
    exited = threading.Event()

    def slow():
        cancelled.wait(3)
        exited.set()
        return []

    a = [{"url": "https://example.org/a"}]
    b = a if overlap else [{"url": SOURCE}]
    providers = {"a": lambda: a, "b": lambda: b, "slow": slow}
    monkeypatch.setattr(dr, "_OVERLAP_GRACE_SEC", 0.01)
    rows, _, pending, stop = dr._collect(providers, list(providers), (), "en", 1, cancelled)
    assert exited.wait(2) and set(rows) == {"a", "b"} and pending == ["slow"]
    assert stop == ("overlap_cutoff" if overlap else "enough_candidates")


def test_title_slot_preserves_top_independent_hits_and_case():
    first = {"title": "mirror", "sources": ["A", "B"]}
    second = dict(first, title="related")
    other = {"title": "independent"}
    exact = {"title": "AbC  42", "url": SOURCE}
    pool = [first, second, other, exact]
    for chosen in ([first], [first, other], [first, exact]):
        assert preserve_title("AbC 42", pool, chosen) == chosen
    assert preserve_title("abc 42", pool, pool[:2]) == pool[:2]
    chosen = preserve_title('"AbC 42"', pool, pool[:2])
    assert chosen[0] == first and chosen[1]["url"] == SOURCE
    assert "selection_reason" not in exact


@pytest.mark.parametrize("failed", [False, True])
def test_refinement_can_use_unread_originals_and_trace_landing(monkeypatch, failed):
    start = "https://example.org/intro"
    redirect = "https://example.org/index"
    urls = [start, redirect]

    def search(q, **kwargs):
        if q != TITLE:
            return {"ok": not failed, "error": "timeout" if failed else "", "results": []}
        return {"ok": True, "results": [{"url": u, "source": "catalog"} for u in urls]}

    def fetch(url, **kwargs):
        assert kwargs["respect_robots"]
        if url == start:
            return Page(url=url, status=200, markdown="context", title="Archive")
        return Page(url=SOURCE, status=200, markdown="original", title=TITLE, body_sha="digest")

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    result = dr.deep_research(TITLE, max_fetch=1)
    assert [r["fetched"] for r in result["rounds"]] == [1, 1]
    assert result["rounds"][1]["ok"] == (not failed)
    citation = result["citations"][1]
    assert citation["url"] == SOURCE and citation["input_url"] == redirect
    assert citation["archive_ref"] == "digest"
    assert citation["discovery"] == {"round": 1, "query": TITLE, "rank": 2, "sources": ["catalog"]}
    v1 = dr.deep_research(TITLE, schema_version=1, max_fetch=1)
    assert len(v1["fetched"]) == 1 and "input_url" not in v1["fetched"][0]


def test_source_reports_separate_filtering_failures_and_empty_returns():
    import json
    from urllib.error import HTTPError
    from wsc.search.providers import ProviderRows, clean_rows

    def restricted():
        raise HTTPError("private", 429, "private", {}, None)

    tasks = {
        "missing": lambda: ProviderRows(state="unavailable"),
        "empty": lambda: ProviderRows(),
        "unexplained": lambda: [],
        "blocked": restricted,
        "timed": lambda: (_ for _ in ()).throw(TimeoutError("private")),
        "crash": lambda: (_ for _ in ()).throw(RuntimeError("private")),
        "clean": lambda: clean_rows([dict(url="file:///private")], query="q", source="clean"),
        "scope": lambda: [dict(url="https://publisher.example.org.fiction.test/private")],
        "valid": lambda: [dict(url=SOURCE), dict(url="https://other.example/private")],
    }
    reports = {}
    rows, _, pending, stop = dr._collect(tasks, list(tasks), ("publisher.example.org",), "en", 3,
                                         threading.Event(), reports=reports)
    assert stop == "complete" and not pending and list(rows) == ["valid"]
    assert {k: v["state"] for k, v in reports.items()} == {
        "missing": "unavailable", "empty": "empty", "unexplained": "unknown", "blocked": "restricted",
        "timed": "timeout", "crash": "failed", "clean": "filtered", "scope": "off_scope", "valid": "usable"}
    assert reports["clean"]["filtered"] == reports["valid"]["off_scope"] == 1
    assert "private" not in json.dumps(reports)


def test_followup_uses_live_availability_without_repeating_blocked_routes(monkeypatch):
    from wsc.search.providers import ProviderRows
    from wsc.search.brief import render_brief

    calls = []
    def unavailable(q, n, *args, **kw):
        calls.append(q)
        return ProviderRows(state="unavailable")

    monkeypatch.setattr(dr, "available_tier0_providers", lambda: [])
    for name in ("search_mcporter", "search_openserp", "search_tailnet_searxng", "search_ddgs"):
        monkeypatch.setattr(dr, name, unavailable)
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k: (rows[:top_k], "test"))
    monkeypatch.setattr(dr, "fetch", lambda *args, **kw: pytest.fail("no usable URL"))
    monkeypatch.setattr(dr, "search_arxiv", lambda *a, **kw: pytest.fail("off-scope first party"))
    q = "site:publisher.example.org TIDE-LOG survey"
    first = dr.deep_research(q)
    assert len(calls) == 5 and first["evidence"]["halt"] == "no_available_sources"
    assert "当前不可用" in render_brief(first) and "no_candidates" in first["evidence"]["gaps"]

    calls.clear()
    attempted = []
    def online(query, n):
        attempted.append(query)
        return ProviderRows([dict(url="https://other.example/")])
    monkeypatch.setattr(dr, "search_ddgs", online)
    second = dr.deep_research(q)
    assert len(calls) == 4 and attempted == [q, "site:publisher.example.org TIDE-LOG"]
    assert second["rounds"][1]["source_reports"]["openserp"]["state"] == "skipped"
    assert "限定范围外" in render_brief(second)


def test_ddgs_failure_states_do_not_disclose_query_or_response(monkeypatch):
    import ddgs
    from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException
    from wsc.search.providers import search_ddgs

    for error, expected in [(TimeoutException("private"), "timeout"),
                            (RatelimitException("private"), "restricted"),
                            (DDGSException(RatelimitException("private")), "restricted"),
                            (DDGSException(TimeoutError("private")), "timeout"),
                            (DDGSException("No results found."), "empty"),
                            (DDGSException("private"), "failed")]:
        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(ddgs, "DDGS", fail)
        rows = search_ddgs("private", 4)
        assert not rows and rows.state == expected
        assert "private" not in repr(vars(rows))


@pytest.mark.parametrize("engine", ["ddgs", "openserp"])
def test_site_filter_precedes_display_cut_without_extra_reads(monkeypatch, engine):
    calls = []
    def search(q, n, **kw):
        calls.append(n)
        return [dict(url="https://off.example/"), dict(url=SOURCE)][:n]
    monkeypatch.setattr(dr, "search_" + engine, search)
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k: (rows[:top_k], "test"))
    d = dr.federated_search("site:publisher.example.org item", limit=1, engines=(engine,))
    assert len(calls) == 1 and [r["url"] for r in d["results"]] == [SOURCE]
    assert d["source_reports"][engine]["off_scope"] == 1
    d = dr.federated_search("item", limit=1, engines=(engine,))
    assert calls[-1] == 1 and d["count"] == 1


@pytest.mark.parametrize("case", ["identifier", "text", "declaration", "not_returned", "offsite",
                                  "bare_link", "none", "refused", "next_round"])
def test_retain_filtered_provider_candidates_without_opening_the_web(monkeypatch, case):
    from wsc.search.brief import render_brief

    note = "https://archive.example/notes"
    spare = "https://archive.example/glossary"
    wanted = "https://archive.example/data/WAVE-DATA/"
    if case == "offsite":
        wanted = "https://archive.example.invalid/data/WAVE-DATA/"
    q = "site:archive.example " + ("WAVE-DATA " if case == "identifier" else "") + "height"
    queries, reads = [], []

    def search(query, n):
        queries.append(query)
        urls = [note, spare] if case == "not_returned" else [note, spare, wanted]
        return [dict(url=u, source="ddgs", title="Row " + str(i)) for i, u in enumerate(urls[:n])]

    def read(url, **kw):
        assert kw["respect_robots"]
        reads.append(url)
        body, links, html = "Recorded height in the channel.", [], ""
        if url == note:
            if case != "none":
                links = [wanted]
            if case == "declaration":
                html = f'<head><link rel="cite-as" href="{wanted}"></head>'
            elif case not in {"bare_link", "none"}:
                body = f"Compare [height readings]({wanted}) at this station."
        return Page(url=url, status=403 if case == "refused" and url == note else 200, html=html,
                    title="WAVE-DATA: Summary" if url == wanted else "Row", markdown=body, links=links,
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "search_ddgs", search)
    monkeypatch.setattr(dr, "available_tier0_providers", lambda: [])
    for name in ("search_mcporter", "search_openserp", "search_tailnet_searxng"):
        monkeypatch.setattr(dr, name, lambda *a, **kw: [])
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k: (rows[:top_k], "fixed"))
    direct = dr.federated_search(q, limit=2)
    assert "_pool" not in direct and [r["url"] for r in direct["results"]] == [note, spare]
    queries.clear()
    d = dr.deep_research(q, limit=2, rounds=2 if case == "next_round" else 1,
                         max_fetch=1 if case in {"identifier", "next_round"} else 2)
    assert queries == [q] and len(d["search_hits"]) == 2
    assert all(t["fetched"] <= t["read_limit"] for t in d["rounds"])
    assert "_pool" not in d
    if case in {"identifier", "text", "declaration", "next_round"}:
        assert reads == ([wanted] if case == "identifier" else [note, wanted])
        route = d["citations"][-1]["discovery"]
        assert route["provider_rank"] == 3 and route["sources"] == ["ddgs"]
        assert route["recovered_round"] == 1
        assert d["rounds"][0]["candidates"] == dict(accepted=3, fused=3, displayed=2, retained=1, recovered=1)
        assert "从检索候选中找回" in render_brief(d)
    else:
        assert wanted not in reads and set(reads) == {note, spare}
        assert d["rounds"][0]["candidates"]["recovered"] == 0
