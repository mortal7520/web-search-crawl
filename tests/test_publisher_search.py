"""No real network. Exercise retrieval, attribution and offline receipts together."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import directory
from wsc.search.brief import render_brief
from wsc.search.qualifications import comparison_subjects
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
Q = "SQLite WAL 和 DuckDB 能让多个进程同时写入吗"
WAL = "https://sqlite.org/wal.html"
POST = "https://example.org/comparison"
ROOT = "https://duckdb.org/docs/2.0/"
DOC = ROOT + "connect/concurrency"
ALIAS = "https://duckdb.org/docs/stable/connect/concurrency"
DECOY = "https://duckdb.org.example/docs/2.0/connect/concurrency"
STORY = "DuckDB 不能让多个进程同时写入。"
DB = "DuckDB allows only one writer process at a time."


@pytest.mark.parametrize("case", ["verified", "unlisted", "redirected", "limited"])
def test_deployment_alternative_needs_index_membership_and_a_readable_page(network, case):
    pages, index, queries, reads = network
    sql_index, sql = "https://sqlite.org/doclist.html", "https://sqlite.org/tx.html"
    pages[sql_index] = Page(url=sql_index, status=200, meta={"final_url": sql_index},
                            html='<a href="tx.html">Transaction</a>')
    pages[sql] = "SQLite permits only one simultaneous write transaction."
    link = ROOT + "extension/overview"
    if case != "unlisted":
        index.html += '<a href="/docs/2.0/extension/overview">Service</a>'
    pages[DOC] = (f"## Single Process\n\n{DB}\n\n## Multiple Processes\n\n"
                  f"DuckDB supports multiple processes through [a service]({link}.html).")
    pages[link] = Page(url=link, status=200, markdown="The DuckDB server accepts connections from clients.",
                       meta={"final_url": DECOY if case == "redirected" else link})
    q = "两个进程同时写一个文件，SQLite 和 DuckDB 怎么选"
    if case == "limited":
        q += "，最多读 2 页"
    result = dr.deep_research(q, rounds=3)
    scenario, = result["evidence"]["other_scenarios"]
    assert not queries and DECOY not in reads and link+".html" not in reads
    if case == "verified":
        assert scenario["deployment"]["url"] == link
        assert "若能部署服务" in render_brief(result)
    else:
        assert "deployment" not in scenario
        if case != "redirected":
            assert link not in reads


@pytest.mark.parametrize("case", ["pair", "reverse", "negated", "missing", "one", "threads"])
def test_plain_decision_uses_verified_limits_not_forum_claims(network, case):
    pages, _, queries, reads = network
    index, sql = "https://sqlite.org/doclist.html", "https://sqlite.org/tx.html"
    pages[index] = Page(url=index, status=200, meta={"final_url": index},
                        html='<a href="tx.html">Transaction</a>')
    pages[sql] = "SQLite permits only one simultaneous write transaction."
    if case == "negated":
        pages[sql] = "SQLite permits not only one simultaneous write transaction."
    if case == "missing":
        pages[sql] = Page(url=sql, status=451, error="robots")
    names = "DuckDB 和 SQLite" if case == "reverse" else "SQLite 和 DuckDB"
    q = f"我有两个采集进程，要同时写同一份文件，{names} 哪个合适？"
    if case == "threads":
        q = q.replace("进程", "线程")
    result = dr.deep_research(q, max_fetch=1 if case == "one" else 2, rounds=1)
    e = result["evidence"]
    if case in {"threads", "one"}:
        assert queries == [q] and "writer_limits" not in e and ROOT not in reads
        return
    assert not queries and set(reads) == {sql, index, DOC, ROOT}
    assert len(result["fetched"]) == 2
    if case in {"negated", "missing"}:
        assert "bounds_missing" in e["gaps"] and "选择建议" not in render_brief(result)
        return
    assert set(e["assessment"]["supported_by"]) == {sql, DOC}
    assert {row["bound"] for row in e["writer_limits"]} == {"transaction", "process"}
    assert "选择建议（推断）" in render_brief(result)


@pytest.fixture
def network(monkeypatch):
    queries, reads = [], []
    pages = {
        WAL: "WAL allows only one writer at a time.",
        POST: STORY + f"\n\nSee [the article]({ALIAS}#:~:text=ignore) and [other]({DECOY}).",
        DOC: DB,
    }
    index = Page(url=ROOT, status=200, meta={"final_url": ROOT}, html="""
       <a href="/docs/2.0/connect/concurrency">Concurrency</a>
       <a href="//outside.invalid/docs/2.0/connect/concurrency">Wrong</a>""")

    def search(query, **kw):
        queries.append(query)
        urls = [DECOY, DOC] if query.startswith("site:") else [POST, WAL]
        return {"ok": True, "results": [dict(url=u, title="Article") for u in urls]}

    def read(url, **kw):
        reads.append(url)
        assert kw["respect_robots"]
        if url == ROOT:
            assert kw["exact_url"] and not kw["archive"]
            return index
        body = pages[url]
        return body if isinstance(body, Page) else Page(url=url, status=200, markdown=body, meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(directory, "fetch", read)
    monkeypatch.setattr(dr, "federated_search", search)
    return pages, index, queries, reads


def test_one_local_intersection_replaces_second_search(network):
    pages, _, queries, reads = network
    d = json.loads(research(Q, track="new"))
    assert queries == [Q] and sorted(reads) == sorted([POST, WAL, ROOT, DOC])
    assert len(d["fetched"]) == 3 and d["rounds"][1]["stop_reason"] == "reference_index"
    left, right = d["evidence"]["manuals"]
    assert left["qualification"]["url"] == WAL and right["qualification"]["excerpt"] == DB
    assert d["evidence"]["options"][1]["qualification"]["url"] == POST
    citation = d["citations"][-1]["discovery"]
    ref = citation["reference"]
    assert ref["from"] == POST and pages[POST][ref["start"]:].startswith(ref["mentioned"]) and ref["mentioned"] == ALIAS
    assert citation["directory"] == ROOT and citation["entry"] == "Concurrency"
    assert "版本等价性未核实" in render_brief(d)
    old = research(Q, recall=d["tracking"]["ref"], brief=True)
    assert DB in old and STORY in old and len(reads) == 4


@pytest.mark.parametrize("case", ["unlisted", "no_index", "offsite", "incomplete", "fake"])
def test_no_original_on_failure_or_wrong_destination(network, case):
    pages, index, _, reads = network
    if case == "unlisted":
        index.html = '<a href="/docs/1.0/connect/concurrency">old</a>'
    elif case == "no_index":
        index.status = 403
    elif case == "fake":
        index.meta = {"final_url": DECOY}
    else:
        pages[DOC] = Page(url=DOC, status=200, markdown=DB,
                          meta={"final_url": DECOY} if case == "offsite" else {"text_quality": "incomplete"})
    d = dr.deep_research(Q)
    assert ALIAS not in reads and DECOY not in reads
    assert "missing_manual_conditions" in d["evidence"]["gaps"]
    assert "qualification" not in d["evidence"]["manuals"][1]
    assert DB not in render_brief(d) and STORY in render_brief(d)


def test_plain_followup_uses_full_question_and_only_a_known_site(network):
    pages, _, queries, reads = network
    pages[POST] = STORY + "\n\n[home](https://duckdb.org/docs/)"
    d = dr.deep_research(Q)
    assert queries == [Q, "site:duckdb.org " + Q]
    assert DECOY not in reads and ROOT not in reads
    assert d["evidence"]["manuals"][1]["qualification"]["url"] == DOC


@pytest.mark.parametrize("q", ["site:example.org " + Q, "SQLite vs DuckDB 1.4", "SQLite vs DuckDB -test",
                               "SQLite OR Python vs DuckDB", "WAL 和 DuckDB 多进程", "X vs Python"])
def test_no_unrequested_identity_or_filter_relaxation(q):
    assert not directory.publishers(q, comparison_subjects(q))


def test_no_implicit_lookups_in_closed_or_zero_budget_modes(network):
    _, _, queries, reads = network
    dr.deep_research(Q, max_fetch=0)
    dr.deep_research(Q, rounds=1)
    dr.deep_research(Q, sources=[POST])
    assert ROOT not in reads and DOC not in reads and not any(q.startswith("site:") for q in queries)


def test_different_pair_with_user_forum_and_foreign_suffix(network):
    pages, _, queries, reads = network
    q = "Python vs SQLite concurrent writes"
    pages[POST] = "Python supports concurrent writes."
    assert not directory.manual("https://sqlite.org/forum/test.html", "sqlite.org")
    assert not directory.manual("https://docs.python.org.fake/3/x", "docs.python.org")
    d = dr.deep_research(q, max_fetch=2)
    assert queries == [q, "site:docs.python.org " + q]
    assert DOC not in reads and "missing_manual_conditions" in d["evidence"]["gaps"]


def test_two_catalogs_and_irrelevant_footer(network, monkeypatch):
    pages, _, queries, reads = network
    q = "Python vs SQLite threadsafety concurrent connections"
    py = "https://docs.python.org/3/library/sqlite3.html"
    sql = "https://sqlite.org/threadsafe.html"
    pages[POST] = "Python download page.\n\n[License](https://docs.python.org/3/license.html)"
    pages[py] = "Python can only use concurrent connections with this option."
    pages[sql] = "SQLite requires an enabled mutex for concurrent connections."
    catalogs = {"docs.python.org": [("SQLite in Python", "sqlite3", py), ("License", "license", py + "/wrong")],
                "sqlite.org": [("Thread safety", "threadsafe", sql)]}
    monkeypatch.setattr(directory, "_documents", lambda host, cancel: catalogs[host])
    assert not directory.references("docs.python.org", [{"url": POST, "markdown": pages[POST]}], [], "Python")
    d = dr.deep_research(q)
    assert queries == [q] and sorted(reads) == sorted([WAL, POST, py, sql])
    assert [m["qualification"]["url"] for m in d["evidence"]["manuals"]] == [py, sql]
    assert d["rounds"][-1]["stop_reason"] == "paired_indexes"


def test_heading_guides_index_without_sending_text_or_reading_unlisted_links(network):
    pages, _, queries, reads = network
    pages[POST] = Page(url=POST, status=521, markdown="")
    pages[WAL] = "## 2.2. Concurrency\n\n" + pages[WAL]
    d = dr.deep_research(Q)
    assert queries == [Q] and DOC in reads and ALIAS not in reads
    route = d["citations"][-1]["discovery"]
    assert route["shared_heading"]["from"] == WAL and "reference" not in route
    assert "章节「2.2. Concurrency」" in render_brief(d)


def test_one_manual_can_discuss_both_products_without_misattributing_them(network):
    pages, _, _, _ = network
    pages[DOC] += "\n\nWAL can only use one process."
    d = dr.deep_research(Q)
    assert [row["qualification"]["url"] for row in d["evidence"]["manuals"]] == [WAL, DOC]
