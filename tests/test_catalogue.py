"""A licensed catalogue is evidence even when a provider is offline. Never infer web access."""
import hashlib
import importlib
import json

import pytest

from wsc.search import catalogue as cat
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")


@pytest.fixture
def installed(tmp_path, monkeypatch):
    src = tmp_path / "works.csv"
    src.write_text(
        "Title,Artist,Date,Classification,AccessionNumber,ObjectID\n"
        '"Cold\nSky",Joan Lune,2002,Print,A.2,72\n'
        "Cold Sky,René Couleur,1882,Painting,B.9,34\n"
        "Sky,Rain Winter,1980,Drawing,C.7,02\n", encoding="utf-8")
    monkeypatch.setattr(cat, "_INDEX", tmp_path / "test.db")
    monkeypatch.setattr(cat, "_DIGEST", hashlib.sha256(src.read_bytes()).hexdigest())
    assert cat.install(src) == 3
    return src


def test_title_only_keeps_different_creators(installed, monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=False, error="offline"))
    monkeypatch.setattr(dr, "fetch", lambda *a, **kw: pytest.fail("must never fetch a catalogue URL"))
    out = json.loads(research("Cold Sky"))
    assert out["ok"] and not out["citations"] and not out["fetched"]
    assert "search_failed" in out["evidence"]["gaps"]
    assert "ambiguous_catalogue_records" in out["evidence"]["gaps"]
    rows = out["evidence"]["catalogue"]["records"]
    assert [(r["record"], r["accession"]) for r in rows] == [(1, "A.2"), (2, "B.9")]
    assert cat.lookup("Cold Sky", 1)["more"]
    assert "未确定具体对象" in research("Cold Sky", brief=True)


def test_title_and_artist_hold_together_when_web_results_are_namesakes(installed, monkeypatch):
    from wsc.kernel.models import Page
    queries = []

    def web(query, **kw):
        queries.append(query)
        return dict(ok=True, results=[dict(url="https://example.org/soda", title="Sky (soft drink)")])

    monkeypatch.setattr(dr, "federated_search", web)
    monkeypatch.setattr(dr, "fetch", lambda url, **kw: Page(
        url=url, title="Sky (soft drink)", status=200, markdown="Sky is a new drink."))
    out = dr.deep_research("Rene Couleur Cold Sky")
    assert queries == ['"Cold Sky" "Rene Couleur"', "Rene Couleur Cold Sky"]
    hit, = out["evidence"]["catalogue"]["records"]
    assert hit["artist"] == "René Couleur" and hit["basis"] == "title_and_artist"
    assert not out["evidence"]["direct"]
    assert not out["fetched"] and out["evidence"]["weak_matches"] == ["https://example.org/soda"]
    assert "B.9" in research("Cold Sky Rene Couleur", brief=True)
    for s in ["Cold Sky Joan", "Cold Sky 2003", "Cold Sky OR Sky", "Cold Sky -Rain", "Sky Cold"]:
        assert not cat.lookup(s, 6)


def test_catalogue_cannot_override_user_scope_or_budget(installed, monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=[]))
    for opts in (dict(max_fetch=0), dict(limit=0), dict(platform="github"), dict(target="Cold"),
                 dict(schema_version=1)):
        assert "catalogue" not in dr.deep_research("Cold Sky", **opts).get("evidence", {})
    assert "catalogue" not in dr.deep_research("site:example.org Cold Sky")["evidence"]
    monkeypatch.setattr(dr, "is_module_enabled", lambda module: False)
    assert "catalogue" not in dr.deep_research("Cold Sky")["evidence"]


def test_bad_update_does_not_replace_installed_records(installed):
    installed.write_bytes(b"bad data")
    with pytest.raises(ValueError):
        cat.install(installed)
    assert len(cat.lookup("Cold Sky", 6)["records"]) == 2
    cat._INDEX.write_bytes(b"corrupt")
    assert cat.lookup("Cold Sky", 6) == {"error": "catalogue_unavailable"}


def test_stronger_late_evidence_revives_a_weak_candidate(installed, monkeypatch):
    url = "https://example.org/archive"
    record = "https://www.moma.org/collection/works/34"
    batches = iter([[dict(url=url, title="Sky")],
                    [dict(url=url, title="Cold Sky"), dict(url=record, title="Museum")]])
    monkeypatch.setattr(dr, "federated_search", lambda *args, **kw: dict(ok=True, results=next(batches)))
    from wsc.kernel.models import Page
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="Cold Sky"))
    result = dr.deep_research("Cold Sky Rene Couleur")
    assert [r["fetched"] for r in result["rounds"]] == [0, 2]
    assert "weak_matches" not in result["evidence"]


@pytest.mark.parametrize("first,second", [(0, 4), (1, 4), (3, 3), (4, 2)])
def test_reuse_only_unspent_budget_without_reviving_empty_hits(installed, monkeypatch, first, second):
    from wsc.kernel.models import Page
    weak = "https://example.org/soda"
    rows = [dict(url=f"https://archive.example/{n}", title="Cold Sky") for n in range(10)]
    batches = iter([[dict(url=weak, title="Sky"), *rows[:first]],
                    [dict(url=weak, title=""), *rows[first:]]])
    monkeypatch.setattr(dr, "federated_search", lambda *args, **kw: dict(ok=True, results=next(batches)))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="Cold Sky"))
    result = dr.deep_research("Cold Sky Rene Couleur")
    assert [r["fetched"] for r in result["rounds"]] == [first, second]
    assert result["evidence"]["weak_matches"] == [weak]
    assert all(p["url"] != weak for p in result["fetched"])
