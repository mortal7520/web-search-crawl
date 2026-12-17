"""A detached connector has no path to its data or publisher, including via fallback."""
import importlib
from threading import Event

import pytest

from wsc.search import catalogue, directory
from wsc.search.observation import Observation

dr = importlib.import_module("wsc.search.deep_research")


def test_detached_directories_leave_general_search_reachable(monkeypatch):
    query = "两个进程同时写一个文件，SQLite 和 DuckDB 怎么选"
    assert directory.select_index("Python asyncio")
    assert Observation(query).writer_comparison
    calls = []
    monkeypatch.setenv("WSC_DISABLE_MODULES", "research_directories")
    monkeypatch.setattr(directory, "fetch", lambda *a, **k: pytest.fail("disabled publisher read"))
    assert not directory.select_index("Python asyncio")
    assert not directory._documents("sqlite.org", Event())
    assert not Observation(query).writer_comparison
    monkeypatch.setattr(dr, "federated_search", lambda q, **k: calls.append(q) or {"ok": True, "results": []})
    result = dr.deep_research(query, rounds=1)
    assert calls == [query]
    assert "writer_limits" not in result["evidence"]
    monkeypatch.delenv("WSC_DISABLE_MODULES")
    assert Observation(query).writer_comparison


def test_detached_catalogue_does_not_consult_index_or_use_publisher_aliases(monkeypatch):
    monkeypatch.setenv("WSC_DISABLE_MODULES", "research_catalogue")
    monkeypatch.setattr(catalogue, "work_request", lambda *a: pytest.fail("disabled catalogue parsing"))
    assert catalogue.lookup("Cold Sky", 1) == {}
    monkeypatch.setattr(dr, "work_locator", lambda *a: pytest.fail("disabled publisher locator"))
    monkeypatch.setattr(catalogue, "lookup", lambda *a: pytest.fail("disabled catalogue lookup"))
    calls = []
    monkeypatch.setattr(dr, "federated_search", lambda q, **k: calls.append(q) or {"ok": True, "results": []})
    result = dr.deep_research("《寒空》，只要油画", rounds=1)
    assert calls == ["《寒空》，只要油画"]
    assert "catalogue" not in result["evidence"]
    assert directory.select_index("Python asyncio")


def test_previous_criteria_calls_match_connector():
    from wsc.search import criteria
    sample = {"date": "1937", "artist": "S. M."}
    baseline = dict(sample)
    terms = {"year": "1937"}
    catalogue.evaluate(baseline, terms, set(), str.casefold)
    criteria.evaluate(sample, terms, set(), str.casefold)
    assert sample == baseline
    assert criteria.work_request("《寒空》") == catalogue.work_request("《寒空》")
    assert criteria._year("1937") == catalogue._year("1937")
