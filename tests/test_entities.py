"""Literal title lookup. The untrusted translation is never an identity or a request."""
import hashlib
import importlib
from urllib.parse import quote

import pytest

from wsc.kernel.models import Page
from wsc.search import catalogue
from wsc.search.brief import render_brief

dr = importlib.import_module("wsc.search.deep_research")
Q = "《晨光》，1900年，只要油画"
URL = "https://zh.wikipedia.org/wiki/" + quote("晨光")
LINK = "https://en.wikipedia.org/wiki/Morning_Sun"
HTML = f"""<link rel="canonical" href="{URL}">
<h1 id="firstHeading">晨光</h1>
<div class="mw-parser-output"><p></p><p>《晨曦》是作品。</p></div>
<a href="https://en.wikipedia.org/wiki/Spurious" hreflang="en">See also</a>
<li class="interlanguage-link"><a href="{LINK}" hreflang="en">English</a></li>"""


@pytest.fixture
def local(tmp_path, monkeypatch):
    path = tmp_path / "works.csv"
    path.write_text("Title,Artist,Date,Classification,Medium,AccessionNumber,ObjectID\n"
                    "Morning Sun,A,1900,Painting,Oil on canvas,R1,20\n"
                    "Morning Sun,B,1901,Print,Ink,R2,21\n", encoding="utf8")
    monkeypatch.setattr(catalogue, "_INDEX", tmp_path / "db")
    monkeypatch.setattr(catalogue, "_DIGEST", hashlib.sha256(path.read_bytes()).hexdigest())
    catalogue.install(path)
    calls = []

    def read(url, **kw):
        calls.append(url)
        assert kw["exact_url"] and kw["engine"] == "http" and kw["respect_robots"]
        return Page(url=url, status=200, meta={"final_url": url}, markdown="A work", html=HTML)

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "federated_search", lambda q, **kw: calls.append(q) or dict(ok=False, error="offline"))
    return calls


def test_new_title_recovers_candidates_not_identity(local):
    result = dr.deep_research(Q, max_fetch=1, rounds=3)
    assert local == [Q, URL]
    e = result["evidence"]
    assert result["ok"] and not e["direct"] and "identity_unverified" in e["gaps"]
    assert [item["title"] for item in e["alternate_titles"]] == ["晨曦", "Morning Sun"]
    assert e["catalogue"]["counts"] == {"match": 0, "unknown": 1, "conflict": 1}
    first, second = e["catalogue"]["records"]
    assert first["checks"] == {"title": "unknown", "year": "match", "medium": "match"}
    assert second["checks"]["year"] == second["checks"]["medium"] == "conflict"
    assert "译名对应 晨光 未核实" in render_brief(result)
    assert catalogue.lookup(Q, 1)["error"] == "title_not_resolved"


@pytest.mark.parametrize("text,opts", [
    (Q, {"rounds": 1}), (Q, {"limit": 0}), (Q, {"max_fetch": 0}),
    (Q, {"platform": "github"}), (Q, {"target": "Morning"}), (Q, {"schema_version": 1}),
    ("site:example.org " + Q, {}), ("不要" + Q, {}), ("《晨光》，限定未知版次", {})])
def test_no_lookup_outside_user_scope(local, text, opts):
    dr.deep_research(text, **opts)
    assert URL not in local


def test_closed_pool_and_original_query_only(local):
    dr.deep_research(Q, sources=["https://example.org/"])
    assert local == ["https://example.org/"]


@pytest.mark.parametrize("status,landing,html", [
    (403, URL, HTML), (200, URL + "?q=1", HTML),
    (200, URL, HTML.replace("《晨曦》", "某个地区")),
    (200, URL, HTML.replace("zh.wikipedia.org/", "zh.wikipedia.org.invalid/")),
    (200, URL, HTML.replace(">晨光<", ">同名异物<")),
    (200, URL, HTML.replace("晨曦", "晨光").replace(LINK, LINK + "%2Fother"))])
def test_do_not_route_from_unverified_or_nonwork_pages(local, monkeypatch, status, landing, html):
    monkeypatch.setattr(dr, "fetch", lambda url, **kw: Page(
        url=url, status=status, meta={"final_url": landing}, html=html, markdown="Body"))
    result = dr.deep_research(Q)
    assert not result["ok"] and not result["citations"] and not result["evidence"].get("alternate_titles")
    assert result["evidence"]["catalogue"]["error"] == "title_not_resolved"


def test_first_round_hit_is_not_requested_twice(local, monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=[{"url": URL}]))
    result = dr.deep_research(Q)
    assert local == [URL] and result["evidence"]["catalogue"]["records"][0]["object_id"] == "20"


def test_search_success_without_readable_material_is_not_a_work(local, monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(
        ok=True, results=[{"url": "https://example.org/no-access"}]))
    monkeypatch.setattr(dr, "fetch", lambda url, **kw: Page(url=url, status=404))
    result = dr.deep_research(Q)
    assert not result["ok"] and result["error"] == "no_readable_sources"
    assert not result["citations"] and len(result["failed_fetches"]) == 2


def test_specific_failures_before_a_title_lookup_survive(local):
    paper = dr.deep_research("2306.12345v3", max_fetch=0)
    assert not paper["ok"] and paper["error"] == "no_fetch_budget"
    first = dr.deep_research(Q, rounds=1)
    assert not first["ok"] and first["error"] == "offline"
    assert local == [Q]


def test_zero_candidates_cannot_confirm_a_requested_work(local, monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=[]))
    result = dr.deep_research(Q, rounds=1)
    assert not result["ok"] and result["error"] == "no_readable_sources"
    assert not result["fetched"] and not result["citations"] and not local
