"""Cases unknown to the search provider, across language and collection boundaries."""
import importlib
from urllib.parse import quote

import pytest

from wsc.kernel.models import Page
from wsc.search.aliases import language_titles
from wsc.search.brief import render_brief

dr = importlib.import_module("wsc.search.deep_research")
PAGE = "https://en.wikipedia.org/wiki/Blue_river"
ALIAS = "藍川"
VIA = "https://ja.wikipedia.org/wiki/" + quote(ALIAS)
HTML = f'<link rel="canonical" href="{PAGE}"><a hreflang="ja" href="{VIA}">Japanese</a>'
RECORDS = ["https://museum.example/item/01", "https://museum.example/item/02"]


def test_research_tracks_same_title_without_merging_distinct_objects(monkeypatch):
    queries, reads = [], []

    def search(q, **kw):
        queries.append(q)
        if q == "Blue river":
            return dict(ok=True, results=[dict(url=PAGE)])
        return dict(ok=True, results=[dict(url="https://unrelated.example", title="Unrelated"),
                                      *[dict(url=u, title=ALIAS) for u in RECORDS]])

    def read(url, **kw):
        assert kw["respect_robots"] and url != VIA
        reads.append(url)
        if url == PAGE:
            return Page(url=url, markdown="Blue river in print", html=HTML, status=200, meta={"final_url": url})
        ident = "X00" + url[-1]
        return Page(url=url, markdown=f"{ALIAS}\n- **Accession:** {ident}\n- **Year:** 1901", status=200)

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research("Blue river")
    assert queries == ["Blue river", '"藍川"']
    assert set(reads) == {PAGE, *RECORDS}
    e = result["evidence"]
    assert e["alternate_titles"] == [{"from": PAGE, "title": ALIAS, "language": "ja", "via": VIA}]
    assert len(e["title_mentions"]) == 2 and not e["direct"]
    diff, = e["differences"]
    assert diff["field"] == "Accession"
    assert [x["value"] for x in diff["records"]] == ["X001", "X002"]
    for rec, pg in zip(diff["records"], result["fetched"][1:], strict=True):
        assert pg["markdown"][rec["start"]:rec["end"]] == rec["value"]
    assert "X001" in render_brief(result) and "X002" in render_brief(result)


@pytest.mark.parametrize("url", [PAGE + "?q=1", PAGE.replace(".org", ".org.invalid"), PAGE.replace("https", "http")])
def test_only_exact_canonical_articles(url):
    assert not language_titles(url, HTML, "Blue river")
    assert not language_titles(PAGE, HTML, "Blue river 1802")
    for bad in (VIA + "?secret", VIA.replace("ja.", "en."), VIA.replace(".org", ".org.invalid"),
                VIA + "%20site%3Afoo", VIA + "%22", VIA + "%0A", VIA + "%2Fimage"):
        assert not language_titles(PAGE, HTML.replace(VIA, bad), "Blue river")


def test_alternate_names_do_not_override_sites_or_turn_blocked_material_into_proof(monkeypatch):
    def search(q, **kw):
        assert not q.startswith('"藍川"')
        return dict(ok=True, results=[dict(url=PAGE)])
    monkeypatch.setattr(dr, "federated_search", search)
    for status, query in ((451, "Blue river"), (200, "site:wikipedia.org Blue river")):
        monkeypatch.setattr(dr, "fetch", lambda url, **kw: Page(
            url=url, status=status, html=HTML, markdown="Blue river", meta={"final_url": url}))
        result = dr.deep_research(query)
        assert not result["evidence"].get("alternate_titles")
        assert len(result["citations"]) == int(status == 200)
