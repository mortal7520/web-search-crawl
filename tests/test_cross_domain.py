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
             B: ("digital archives", "A digital archive preserves photographs.")}
    d, queries = ask(Q, pages)
    assert d["query"] == Q and queries == [Q[7:-1]]
    assert [c["url"] for c in d["citations"]] == [B]
    assert d["evidence"]["unmatched_reads"] == [A] and len(d["fetched"]) == 2
    assert "doctor" not in render_brief(d)
    d, queries = ask(Q, {A: (Q, "A DO is an osteopathic physician.")})
    assert not d["ok"] and not d["citations"] and d["error"] == "topic_unverified"
    assert queries == [Q[7:-1], Q]


def test_one_word_definitions_do_not_verify_a_question(ask):
    d, queries = ask(Q, {A: ("Digital", "Digital, a dictionary definition.\n\n[Source](https://example.org/archives)"),
                         B: ("digital archives and storage", "The adjective digital is very common.")})
    assert not d["citations"] and d["error"] == "topic_unverified"
    assert d["evidence"]["unmatched_reads"] == [B, A]
    assert len(queries) == 2 and len(d["fetched"]) == 2


@pytest.mark.parametrize("q", ["How do sites store shared files?", "How do a b?", "How DO files work?",
                                'How do we read "digital archives"?', "How do images load site:beta.org?",
                                "How do archives -cloud detect corruption?", "How do v2.3 clients retry?"])
def test_preserve_explicit_constraints(ask, q):
    _, queries = ask(q, {B: ("x", "A page with no topic.")}, rounds=1)
    assert queries == ([q[7:-1]] if "sites store" in q else [q])


LEFT = ("Digital archives compare checksums regularly to detect file corruption. "
        "A checksum cannot tell you which part changed.")
RIGHT = ("For cloud storage, compare the new checksum against the original before archiving. "
         "If the checksums don't agree, check the copy. A checksum might change on conversion.")


def test_two_originals_and_caveats(ask):
    pages = {A: ("Archive", LEFT), B: ("Cloud", RIGHT)}
    d, queries = ask(Q, pages, sources=[A, B])
    assert not queries
    link, = d["evidence"]["method_links"]
    assert link["terms"] == ["compare", "checksum"] and link["applicability"] == "unverified"
    assert len(link["limits"]) == 2 and "might change" in link["limits"][1]["excerpt"]
    for p in link["passages"] + link["limits"]:
        assert p["excerpt"] == pages[p["url"]][1][p["start"]:p["end"]]
        assert p["excerpt"] in render_brief(d)
    from wsc.search.history import _points
    assert all(any(pt[3] == p for pt in _points(d["evidence"])) for p in link["passages"] + link["limits"])


@pytest.mark.parametrize("other", ["", LEFT, "Other heading.\n\n" + LEFT, "~~~\n" + RIGHT + "\n~~~",
                                   RIGHT.replace("compare", "never compare"), RIGHT.replace("compare", "describe"),
                                   "For cloud storage systems use the [manual](https://example.org/compare/checksum).",
                                   "Cloud storage clients compare a checksum once.", "Read my checksum. Compare checksum."])
def test_no_recommendation_from_noise_or_a_copy(ask, other):
    d, _ = ask(Q, {A: ("archive", LEFT), B: (RIGHT, other)}, sources=[A, B])
    assert "method_links" not in d["evidence"]


def test_host_and_asked_concept(ask):
    for q, url in [(Q, A + "/copy"), (Q.replace("file corruption", "checksum changes"), B)]:
        d, _ = ask(q, {A: ("", LEFT), url: ("", RIGHT)}, sources=[A, url])
        assert "method_links" not in d["evidence"]


def test_second_language_and_unrelated_operation(ask):
    q = "档案馆和快递中心怎样识别物品？"
    pages = {A: ("", "档案馆通过比对识别码确认物品的归属。识别码不能证明所有权。"),
             B: ("", "快递中心入库时比对识别码和订单号。每个包裹都由系统分配识别码。")}
    d, _ = ask(q, pages, sources=[A, B])
    lead, = d["evidence"]["method_links"]
    assert lead["terms"] == ["比对", "识别码"]
    assert "不能" in lead["limits"][0]["excerpt"]
