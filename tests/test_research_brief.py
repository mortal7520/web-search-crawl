"""Verify the user receives new, attributable information without another search."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import passage
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URL = "https://field.example/report"
QUESTION = "测站 校准"
TEXT = ("测站校准采用石英时钟与基准天线。\n" + "无关材料\n" * 1300 +
        "石英时钟与基准天线在冬季会受积雪遮挡。\n冬季记录只覆盖山脚，山顶未测。")


def test_ordinary_output_finds_unasked_limitation_after_preview(monkeypatch, capsys):
    calls = []

    def read(url, **kw):
        assert kw["respect_robots"]
        calls.append(url)
        return Page(url=url, status=200, markdown=TEXT)

    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=[dict(url=URL)]))
    monkeypatch.setattr(dr, "fetch", read)
    assert main(["research", QUESTION, "--brief"]) == 0
    output = capsys.readouterr().out.strip()
    assert "山顶未测" in output and URL in output
    assert output == research(QUESTION, brief=True)
    data = json.loads(research(QUESTION))
    assert "山顶未测" not in data["fetched"][0]["markdown"]
    hit, = data["evidence"]["passages"]
    assert hit["additional"]["start"] > 6000
    for excerpt in (hit, hit["additional"]):
        assert TEXT[excerpt["start"]:excerpt["end"]] == excerpt["excerpt"]
    assert calls == [URL] * 3


def test_unrelated_or_failed_material_is_not_an_answer(monkeypatch):
    assert passage("Entirely unrelated text without the requested topic.", "测站 校准") is None
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=[dict(url=URL)]))
    monkeypatch.setattr(dr, "fetch", lambda *a, **k: Page(url=URL, status=451, error="denied", markdown=TEXT))
    summary = research(QUESTION, brief=True)
    assert "denied" in summary and "山顶未测" not in summary
    assert not json.loads(research(QUESTION, schema_version=1, brief=True))["ok"]


@pytest.mark.parametrize("line,expected", [
    ("[![Logo](icon)]({})", 2), ("- [Menu]({})", 2),
    ("[Source](https://field.example) cites [Methods]({})", 1),
])
def test_other_provider_beats_navigation_but_not_a_citation(monkeypatch, line, expected):
    urls = [URL, "https://field.example/about", "https://station.example/data"]
    rows = [dict(url=u, source="same" if i < 2 else "new") for i, u in enumerate(urls)]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=rows))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: (
        Page(url=u, status=200, markdown=line.format(urls[1]), links=[urls[1]]) if u == URL
        else Page(url=u, status=200, markdown="actual data")))
    result = dr.deep_research(QUESTION, max_fetch=2, rounds=1)
    assert [p["url"] for p in result["citations"]] == [URL, urls[expected]]
    assert bool(result["evidence"]["discoveries"]) == (expected == 1)


def test_document_recovery_uses_original_question_for_two_distinct_passages(monkeypatch):
    asked = []
    query = "site:field.example TIDE-OBS conductivity salinity"
    body = "Conductivity is recorded at the surface.\nSalinity is measured only at high tide."

    def lookup(q, **kw):
        asked.append(q)
        return dict(ok=True, results=[] if q == query else [dict(url=URL)])

    monkeypatch.setattr(dr, "federated_search", lookup)
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=body))
    result = json.loads(research(query))
    assert asked == [query, "site:field.example TIDE-OBS"]
    hit, = result["evidence"]["passages"]
    other = hit["additional"]
    assert {"conductivity", "salinity"} <= set(hit["matched"] + other["additional_matches"])
    assert other["end"] <= hit["start"] or hit["end"] <= other["start"]
    for suffix in (" -estuary", ' "literal"', " v2", " OR seawater", " filetype:pdf"):
        assert dr._document_query(query + suffix) == query + suffix


def test_navigation_then_body_reference(monkeypatch):
    urls = [URL, "https://field.example/summary", "https://station.example/data"]
    rows = [dict(url=u) for u in urls]
    text = f"- [Menu]({urls[2]})\nThe survey uses [station data]({urls[2]}) collected in May."
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=rows))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: (
        Page(url=u, status=200, markdown=text, links=urls[2:]) if u == URL
        else Page(url=u, status=200, markdown="station data")))
    r = dr.deep_research("station", max_fetch=2, rounds=1)
    proof, = r["evidence"]["discoveries"]
    assert proof["excerpt"] == text.splitlines()[1]


def test_partial_scope_separates_usable_evidence_from_attempts(monkeypatch, capsys):
    from wsc.search.brief import render_brief
    urls = [URL, URL + "-unrelated", URL + "-denied", URL + "-unread"]

    def read(url, **kw):
        assert kw["respect_robots"] and kw["exact_url"]
        return Page(url=url, status=403 if url == urls[2] else 200,
                    markdown=TEXT if url != urls[1] else "Something completely unrelated.",
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research(QUESTION, sources=urls, max_fetch=3)
    assert d["evidence"]["assessment"]["supported_by"] == [URL]
    brief = render_brief(d)
    assert brief.splitlines()[1].endswith("[1]") and "指定来源  4 条中有 2 条可回查" in brief
    assert "读取 3 次" in brief and "1 次读取失败" in brief and "指定来源未读  " + urls[-1] in brief
    assert "停止原因  仅核对指定来源" in brief and "读取额度已用完" in brief
    assert "403 未取得可用正文" in brief
    assert brief.index("与问题相关的原文") < brief.index("原文中还提到") < brief.index("缺口与失败")
    args = ["research", QUESTION, "--max-fetch", "3", "--brief"]
    for url in urls:
        args.extend(["--source", url])
    assert main(args) == 0
    assert capsys.readouterr().out.strip() == brief == research(QUESTION, sources=urls, max_fetch=3, brief=True)


def test_unverified_passage_is_not_a_verified_reference(monkeypatch):
    from wsc.search import brief
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=[dict(url=URL)]))
    monkeypatch.setattr(dr, "fetch", lambda *a, **kw: Page(url=URL, status=200, markdown="Unrelated body"))
    d = dr.deep_research("glacier", rounds=1)
    assert not d["evidence"]["assessment"]["supported_by"]
    assert d["ok"] and d["citations"]
    text = brief.render_brief(d)
    assert "[1]" not in text.splitlines()[1] and "停止原因  已到本次轮数上限" in text
    d["evidence"]["passage_errors"] = [dict(url=URL, reason="section_without_prose")]
    assert "[1] 只找到相关章节线索" in brief.render_brief(d)
