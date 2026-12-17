"""Constrained research never substitutes a different version or asserts an unknown medium."""
import csv
import hashlib
import importlib
import json
import sqlite3

import pytest

from wsc.search import catalogue
from wsc.search.brief import render_brief
from wsc.search.criteria import _year, request_limits, version_request, work_request
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")


def test_scoped_conditions_compose_in_any_order():
    from itertools import permutations

    parts = ["最多看两页", "只查 lab.example", "quartz", "同一页要有“a，最多读 0 页”和“b”"]
    for order in permutations(parts):
        assert request_limits("，".join(order)) == ("quartz", "lab.example", 2, ("a，最多读 0 页", "b"))
    assert request_limits("只在例子.中国搜 quartz，最多读一页，正文里要同时出现“a”和“b”") == (
        "quartz", "例子.中国", 1, ("a", "b"))
    plain = 'notes, "a，最多读 2 页"，x；y'
    assert request_limits(plain) == (plain, "", None, ())


@pytest.mark.parametrize("query", [
    "最多看一页，报告，最多读两页", "报告，只查 lab.example，只看 other.example",
    "只查 lab.example/private，报告", "报告，同一页要有“a”或“b”",
    "报告，正文要有“a”，正文要有“b”", "报告，只看 lab.example，site:other.example",
    "报告，最多看十几页，正文要有“a”",
])
def test_conflicting_controls_are_rejected_before_discovery(query, monkeypatch):
    monkeypatch.setattr(dr, "_execute", lambda *args: pytest.fail("unexpected request"))
    assert dr.deep_research(query)["error"] in {
        "invalid_body_requirement", "invalid_read_limit", "invalid_site_scope"}


@pytest.mark.parametrize("q", ["帮我找 arXiv:2306.12345 的第 3 版", "只要 arXiv 2306.12345v3 的原文",
                               "arXiv：2306.12345 第3版", "2306.12345v3"])
def test_exact_version_in_a_request(q):
    assert version_request(q) == "2306.12345v3"


@pytest.mark.parametrize("q", ["不要 arXiv 2306.12345v3", "2306.12345v3 或 v4", "site:example.com 2306.12345v3",
                               "arXiv:2306.12345 的第0版", "arXiv:2313.12345v3", "2306.12345v3 review"])
def test_no_version_shortcut_for_other_intents(q):
    assert not version_request(q)


@pytest.fixture
def catalogue_data(monkeypatch, tmp_path):
    source = tmp_path / "source.csv"
    with source.open("w", encoding="utf8", newline="") as stream:
        csv.writer(stream).writerows([
            ["Title", "Artist", "Date", "Classification", "Medium", "AccessionNumber", "ObjectID"],
            ["Green Field", "M. Lake", "1897", "Drawing", "Pencil", "A1", "1"],
            ["Green Field", "Jean Blanc", "1900; signed 1903", "Print", "Lithograph", "B2", "2"],
            ["Green Field", "Jane Green", "Paris, April 1900", "Painting", "Oil on panel", "C3", "3"],
            ["Green Field", "René Legrand", "c. 1900", "Painting", "Oil and wax", "D4", "4"],
        ])
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps([["绿野", "Green Field", "Q20", 1], ["布朗", "Jean Blanc", "Q21", 2]]))
    monkeypatch.setattr(catalogue, "_INDEX", tmp_path / "local.sqlite")
    monkeypatch.setattr(catalogue, "_DIGEST", hashlib.sha256(source.read_bytes()).hexdigest())
    catalogue.install(source, labels)
    return catalogue._INDEX


def test_score_before_limit_and_identify_with_proof(catalogue_data):
    d = catalogue.lookup("查《绿野》，1900年，只要油画", 1)
    assert d["counts"] == {"match": 1, "unknown": 1, "conflict": 2}
    row, = d["records"]
    assert row["record"] == 3 and row["medium"] == "Oil on panel"
    assert d["more"] and d["labels"][0]["entity"] == "Q20"
    d = catalogue.lookup("我要布朗画的《绿野》，只要油画", 6)
    assert not d["counts"]["match"]
    assert next(r for r in d["records"] if r["record"] == 2)["checks"] == {
        "artist": "match", "medium": "conflict"}
    assert catalogue.lookup("《Green Field》，作者布朗，1903年", 6)["counts"]["match"] == 0


def test_old_catalogue_and_missing_labels_preserve_uncertainty(catalogue_data):
    with sqlite3.connect(catalogue_data) as db:
        db.execute("ALTER TABLE works DROP COLUMN medium")
        db.execute("DROP TABLE names")
    result = catalogue.lookup("《Green Field》，只要油画", 6)
    assert result["counts"] == {"match": 0, "unknown": 2, "conflict": 2}
    assert catalogue.lookup("《绿野》", 6)["error"] == "title_not_resolved"
    assert catalogue.lookup("Green Field Jane Green", 6)["records"][0]["record"] == 3


def test_filters_survive_discovery_and_no_implicit_alias_disclosure(catalogue_data, monkeypatch):
    queries = []
    monkeypatch.setattr(dr, "federated_search", lambda q, **kw: queries.append(q) or dict(ok=False, error="offline"))
    q = "我要布朗画的《绿野》，只要油画"
    result = json.loads(research(q))
    assert not result["ok"] and queries == [q] and not result["citations"]
    assert "no_verified_catalogue_match" in result["evidence"]["gaps"]
    assert "冲突" in render_brief(result) and "Lithograph" in render_brief(result)
    assert "catalogue" not in dr.deep_research(q, platform="github")["evidence"]
    assert "catalogue" not in dr.deep_research(q, max_fetch=0)["evidence"]
    found = dr.deep_research("《绿野》，作者布朗，1900年，石版画")
    assert found["ok"] and not found["citations"]
    catalogue = found["evidence"]["catalogue"]
    assert catalogue["counts"]["match"] == 1
    item = catalogue["records"][0]
    assert item["accession"] == "B2" and item["artist"] == "Jean Blanc"
    assert item["checks"] == {"artist": "match", "year": "match", "medium": "match"}


@pytest.mark.parametrize("q", ["《绿野》，不是油画", "《绿野》，1900年，1901年", "《绿野》，只要油画，高清图",
                               "《绿野》《海岸》", "《绿野》，site:example.com", "不要《绿野》"])
def test_unparsed_constraints_do_not_disappear(q):
    assert not work_request(q)


@pytest.mark.parametrize("q", ["MoMA的《绿野》", "not Van Gogh的《绿野》", " 的《绿野》",
                               " 画的《绿野》", "《绿野》，只要", "《绿野》，作者Not Jane"])
def test_no_artist_inference_from_possession_or_negation(q):
    assert not work_request(q)


@pytest.mark.parametrize("value", ["before June 1889", "signed June 1890", "c. June 1889", "1900–01"])
def test_qualified_date_cannot_establish_creation_year(value):
    assert not _year(value)


def test_one_match_does_not_hide_unknowns(catalogue_data, monkeypatch):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=False, error="offline"))
    result = json.loads(research("查《绿野》，1900年，只要油画", limit=1))
    assert result["ok"] and "unverified_catalogue_records" in result["evidence"]["gaps"]
    assert "同名记录缺少" in render_brief(result)


@pytest.mark.parametrize("text", ["只在 x.example/path 查 test", "只在 x.example 查 site:evil.example test",
                                  "只在 https://x.example 查 test",
                                  "只在 x.example 和 y.example 查 test", "test，最多读 -1 页"])
def test_ambiguous_bounds_do_not_fall_back_to_web(text, monkeypatch):
    monkeypatch.setattr(dr, "_execute", lambda *args: pytest.fail("unexpected request"))
    assert dr.deep_research(text)["error"] in {"invalid_site_scope", "invalid_read_limit"}


@pytest.mark.parametrize("text", ["查资料，正文必须包含条件", "查资料，正文必须包含“a”或“b”",
                                  "查资料，正文必须包含“ ”", "查资料，正文必须包含“x”，排除其它"])
def test_ambiguous_body_condition_is_not_silently_dropped(text, monkeypatch):
    monkeypatch.setattr(dr, "_execute", lambda *args: pytest.fail("unexpected request"))
    assert dr.deep_research(text)["error"] == "invalid_body_requirement"
