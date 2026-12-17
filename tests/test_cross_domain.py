"""Exercise ordinary research requests, with no provider or local caches."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
Q = "How do digital archives and cloud storage detect file corruption?"
A, B, C = [f"https://{host}.org/page" for host in ("alpha", "beta", "gamma")]


@pytest.fixture
def ask(monkeypatch):
    def run(query, pages, **kwargs):
        searches = []

        def search(q, **opts):
            searches.append(q)
            return dict(ok=True, results=[dict(url=u, title=title) for u, (title, _) in pages.items()])

        def fetch(url, **opts):
            assert opts["respect_robots"]
            title, body = pages[url]
            return Page(url=url, status=200 if body else 403, title=title, markdown=body, meta={"final_url": url})

        monkeypatch.setattr(dr, "federated_search", search)
        monkeypatch.setattr(dr, "fetch", fetch)
        return json.loads(research(query, **kwargs)), searches

    return run


def test_question_focus_and_no_title_drift(ask):
    pages = {A: ("What is a DO?", "How do you become a doctor?"),
             B: ("digital archives", "An archive preserves photographs.")}
    d, queries = ask(Q, pages)
    assert d["query"] == Q and queries == [Q[7:-1]]
    assert [c["url"] for c in d["citations"]] == [B]
    assert d["evidence"]["unmatched_reads"] == [A] and len(d["fetched"]) == 2
    assert "doctor" not in render_brief(d)
    d, queries = ask(Q, {A: (Q, "A DO is an osteopathic physician.")})
    assert not d["ok"] and not d["citations"] and d["error"] == "topic_unverified"
    assert queries == [Q[7:-1], Q]


@pytest.mark.parametrize("q", ["How do sites store shared files?", "How do a b?", "How DO files work?",
                                'How do we read "digital archives"?', "How do images load site:beta.org?",
                                "How do archives -cloud detect corruption?", "How do v2.3 clients retry?"])
def test_preserve_explicit_constraints(ask, q):
    _, queries = ask(q, {B: ("x", "A page with no topic.")}, rounds=1)
    assert queries == ([q[7:-1]] if "sites store" in q else [q])
