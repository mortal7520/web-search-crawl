"""A document number is only a locator until the exact text and heading agree."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.standards import requested_section
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
Q = "RFC 1234 §2.1 What changes?"
URL = "https://www.rfc-editor.org/rfc/rfc1234.txt"
TEXT = ("Network Working Group\nRequest for Comments: 1234    Publisher\n"
        "   2.1.  Heading .......... 3\n" + "Preface\n" * 999 +
        "2.1.  Heading\n\n   SHOULD NOT unless allowed.\n\n"
        "2.1.1.  Exception\n\n   Devices MAY opt in.\n\n2.2.  Another topic\n\n   MUST go.")


@pytest.fixture
def run(monkeypatch):
    def case(text=TEXT, *, final=URL, status=200):
        def read(url, **opts):
            assert url == URL and opts["exact_url"] and opts["respect_robots"] and opts["engine"] == "http"
            return Page(url=url, markdown=text, status=status, meta={"final_url": final})

        monkeypatch.setattr(dr, "fetch", read)
        monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("unexpected search"))
        return json.loads(research(Q, rounds=3))
    return case


def test_exact_witness(run):
    d = run()
    p, = d["evidence"]["passages"]
    assert d["ok"] and len(d["rounds"]) == 1 and len(d["citations"]) == 1
    assert TEXT[p["start"]:p["end"]] == p["excerpt"] and p["start"] > 6000
    assert "Devices MAY" in render_brief(d) and "Another topic" not in render_brief(d)


@pytest.mark.parametrize("bad", [dict(text=TEXT.replace("Comments: 1234", "Comments: 2345")),
                                 dict(text=TEXT.replace("2.1.  Heading", "2.9.  Heading")),
                                 dict(text=TEXT + "\n2.1.  Duplicate\n  Body"), dict(final=URL+"x"),
                                 dict(status=403), dict(final="")])
def test_wrong_text_and_unreadable_are_not_a_hit(run, bad):
    d = run(**bad)
    assert not d["ok"] and d["error"] == "section_unverified" and not d["citations"]
    assert d["failed_fetches"] and not d["evidence"]["direct"]


def test_long_sections_show_the_limit(run):
    d = run(TEXT.replace("Devices MAY opt in.", "Long paragraph.\n\n" * 500))
    assert d["ok"] and "section_partial" in d["evidence"]["gaps"]
    assert "仅展示" in render_brief(d)


@pytest.mark.parametrize("tail", [" RFC 1111", " and section 3", " §5", " site:example.org", " -omit"])
def test_no_silent_relaxation(tail):
    assert requested_section(Q + tail) is None
