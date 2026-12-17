"""A registry is a source of locators, not evidence of the answer."""
import importlib

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.standards import REGISTRY, resolve_status, status_hint

dr = importlib.import_module("wsc.search.deep_research")
Q = "网页报 Too Many Requests，一定要告诉我多久后重试吗？"
URL = "https://www.rfc-editor.org/rfc/rfc6585.txt"
HEADER = "Value,Description,Reference\r\n"
ROW = "429,Too Many Requests,[RFC 6585]"
DOC = ("Request for Comments: 6585\n4.  429 Too Many Requests\n\n   An interval MAY be sent."
       "\n5.  Other\n\n   Noise\n7.  Security Considerations\n7.2.  429 Too Many Requests\n\n   Risk.")


@pytest.fixture
def fetches(monkeypatch):
    pages = {REGISTRY: HEADER + ROW, URL: DOC}
    seen, searches = [], []

    def fetch(url, **kw):
        assert kw["respect_robots"] and kw["exact_url"] and kw["engine"] == "http"
        seen.append(url)
        return Page(url=url, status=200 if pages[url] else 403, markdown=pages[url], meta={"final_url": url})

    def search(query, **kw):
        searches.append(query)
        return dict(ok=True, results=[])

    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr, "federated_search", search)
    return pages, seen, searches


def test_no_identifier(fetches):
    pages, seen, searches = fetches
    d = dr.deep_research(Q, limit=2, max_fetch=2)
    assert seen == [REGISTRY, URL] and not searches
    assert d["rounds"][0]["fetched"] == len(d["fetched"]) == 2
    assert d["ok"] and len(d["citations"]) == 1
    route = d["evidence"]["registry"]
    assert pages[REGISTRY][route["start"]:route["end"]] == ROW
    brief = render_brief(d)
    assert ROW in brief and "An interval MAY" in brief and "Risk." not in brief


@pytest.mark.parametrize("row", ["", ROW + "\n" + ROW, "429,Test,https://other.example/",
                                 "429,Test,[RFC 1][RFC 2]", "429,Test,[RFC 1111, Section 4]"])
def test_unusable_registry_falls_back(fetches, row):
    pages, seen, searches = fetches
    pages[REGISTRY] = HEADER + row
    d = dr.deep_research(Q, rounds=1)
    assert searches == [Q] and seen == [REGISTRY]
    assert "unverified_reference" in d["evidence"]["gaps"] and not d["citations"]


@pytest.mark.parametrize("body", ["", DOC.replace("429 Too", "430 Too"), DOC.replace("6585", "6586")])
def test_index_cannot_stand_in_for_text(fetches, body):
    pages, seen, _ = fetches
    pages[URL] = body
    d = dr.deep_research(Q)
    assert not d["ok"] and not d["citations"] and seen == [REGISTRY, URL]


@pytest.mark.parametrize("args", [dict(limit=1), dict(max_fetch=1), dict(max_fetch=0),
                                  dict(schema_version=1), dict(target="Example"), dict(platform="github")])
def test_restricted_paths(fetches, args):
    dr.deep_research(Q, rounds=1, **args)
    assert not fetches[1]


def test_numeric_and_label():
    assert status_hint("服务器回了 Method Not Allowed，响应呢？") == "405"
    assert status_hint("遇到 HTTP 405 响应怎么办？") == "405"
    row = '405,Method Not Allowed,"[RFC 9110, Section 15.5.6]"'
    st, _ = resolve_status(dict(markdown=HEADER + row, meta={}), "405")
    assert st.section == "15.5.6"
    assert "error" in st.locate("Request for Comments: 9110\n15.5.6.  405 Other\n\n  Test")


@pytest.mark.parametrize("q", ["HTTP 404 vs 405", "HTTP 405 Too Many Requests", "Too Early for work",
                                "网页有 500 个引用", "HTTP 403 site:example.org", "HTTP 409 -blog"])
def test_conflicts(q):
    assert status_hint(q) is None


def test_registry_witness_survives_archiving(tmp_path):
    from wsc.kernel.archive import read_markdown_blob, store_markdown_blob

    text = HEADER + "100,Continue,[RFC 9110]\r\n" + ROW + "\r\n"
    ref = store_markdown_blob(text, archive_dir=tmp_path)
    _, proof = resolve_status(dict(markdown=text, meta={"archive_ref": ref}), "429")
    saved = read_markdown_blob(proof["archive_ref"], archive_dir=tmp_path)
    assert saved == text and saved[proof["start"]:proof["end"]] == ROW
