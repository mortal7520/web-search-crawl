"""Cases unknown to the search provider, across language and collection boundaries."""
import importlib
from urllib.parse import quote

import pytest

from wsc.kernel.models import Page
from wsc.search.aliases import compare_titles, language_titles, locate_title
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


def test_late_title_checks_full_earlier_records_and_ignores_translations(monkeypatch):
    rows = [dict(url=u) for u in [*RECORDS, PAGE, VIA]]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=rows))

    def fetch(url, **kw):
        text = f"https://example.org/label-#{ALIAS}\n" + "x" * 6500 + f"\n{ALIAS}\n- **Number:** A{rows.index(dict(url=url))}  \r\n"
        return Page(url=url, status=200, markdown=text, html=HTML if url == PAGE else "", meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", fetch)
    e = dr.deep_research("Blue river", rounds=1)["evidence"]
    assert [m["url"] for m in e["title_mentions"]] == RECORDS
    assert all(m["start"] > 6000 for m in e["title_mentions"])
    for field in e["differences"][0]["records"]:
        assert fetch(field["url"]).markdown[field["start"]:field["end"]] == field["value"]


@pytest.mark.parametrize("q,expected", [("故宫博物院 千里江山图", "baidu"), ("Tidal survey", "bing")])
def test_openserp_reuses_one_route(monkeypatch, q, expected):
    calls = []
    monkeypatch.setattr(dr, "search_openserp", lambda text, limit, engine, cancel_event: calls.append((text, engine)) or [])
    dr.federated_search(q, engines=("openserp",), cache_ttl=0)
    assert calls == [(q, expected)]


def test_compare_each_shared_alias_once_without_url_fragments():
    assert locate_title("[ref](/a)藍川", "藍川")
    assert locate_title("[ref](https://example.org/a_(2))(South)", "South")
    assert locate_title("[x](</a#Alias>)", "Alias") is None
    assert locate_title("[x](  </a#Alias>)", "Alias") is None
    assert locate_title("[ref]()藍川", "藍川")
    assert locate_title("[x](\n/a#Alias)", "Alias") is None
    assert locate_title("[x](\r\n</a#Alias>)", "Alias") is None
    assert locate_title("[x](\n\nAlias)", "Alias")
    assert locate_title("[x](https://example.org/a_(1)#Alias)", "Alias") is None
    leads = [dict(title=name, **{"from": PAGE}) for name in ("North", "South", "SOUTH")]
    first = "North and South\n**Number:** 1"
    second = "[x](/a_(1)#North) South\n**Number:** 2"
    result = compare_titles(leads, [dict(url=RECORDS[0], markdown=first), dict(url=RECORDS[1], markdown=second)])
    assert len(result["title_mentions"]) == 3
    diff, = result["differences"]
    assert diff["title"] == "South"
    assert [r["value"] for r in diff["records"]] == ["1", "2"]


@pytest.mark.parametrize("status", [200, 451])
def test_read_one_numbered_record_within_budget_and_cite_only_visible_number(monkeypatch, status):
    title = "Blue river morning"
    record = "https://archive.example/objects/726/blue-river-morning"
    urls = ["https://one.example/intro", "https://two.example/post",
            "https://three.example/artworks/836/blue-river", record]
    rows = [dict(url=u, title="Blue river") for u in urls]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=rows))
    body = "Blue river morning on the coast.\n## Reference Number\r\n\r\n1920.391\r\n"

    def read(url, **kw):
        assert kw["respect_robots"]
        if url == record:
            return Page(url=url, status=status, markdown=body)
        return Page(url=url, status=200, markdown="In the morning by the river.")

    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research(title, rounds=1, max_fetch=2)
    assert [p["url"] for p in result["fetched"]] == [urls[0], record]
    e = result["evidence"]
    assert not e["direct"] and e["unread"] == urls[1:3]
    if status == 200:
        item, = e["identifiers"]
        assert item["url"] == record
        assert body[item["start"]:item["end"]] == item["value"] == "1920.391"
        assert "1920.391" in render_brief(result)
    else:
        assert e["identifiers"] == [] and "1920.391" not in render_brief(result)
    assert dr.deep_research(title, rounds=1, max_fetch=1)["fetched"][0]["url"] == urls[0]


@pytest.mark.parametrize("text", [
    "## Details\n\n**Accession Number:** 1920.391",
    "## Catalogue\n### Reference Number\n\n1920.391",
])
def test_heading_does_not_hide_nested_catalogue_fields(text):
    from wsc.search.aliases import identifiers

    item, = identifiers(dict(url=RECORDS[0], markdown=text))
    assert text[item["start"]:item["end"]] == item["value"] == "1920.391"


@pytest.mark.parametrize("value", ["**1920.391**", "#1920.391"])
def test_catalogue_value_is_not_a_label(value):
    from wsc.search.aliases import identifiers

    text = "## Reference Number\n\n" + value
    item, = identifiers(dict(url=RECORDS[0], markdown=text))
    assert text[item["start"]:item["end"]] == item["value"] == value.strip("*")


def test_heading_filter_does_not_change_inline_field_syntax():
    from wsc.search.aliases import record_fields

    assert record_fields("**Box:** # 42")["Box"]["value"] == "# 42"
    assert record_fields("**Outer:** **Inner:** 1920")["Outer"]["value"] == "**Inner:** 1920"
    assert not record_fields("## Details\n\n**Object Number**: 1920.391")
    assert not record_fields("## Reference Number\n\n**1920.391:**")
    text = "**Details:** **1920.391**\n## Details\n\n**Object Number**: 1920.391"
    field = record_fields(text)["Details"]
    assert text[field["start"]:field["end"]] == field["value"] == "1920.391"
