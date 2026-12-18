"""Check section identity and raw coordinates through the user-facing research paths."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import passage, render_brief
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URL = "https://field.example/reference"


def test_ordinary_question_matches_heading_and_inflected_prose(monkeypatch, capsys):
    q = "Caldera storage interruption"
    answer = "Interruptions may occur when the drain\r\nis obstructed."
    text = ("# Storage\r\n\r\n" + ("Background information.\r\n" * 400)
            + "\r\n## [Caldera](#caldera)\r\n\r\n" + answer
            + "\r\n\r\n## Meridian\r\n\r\nA storage interruption can be prevented.\r\n")
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": [{"url": URL}]})
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=text))
    result = json.loads(research(q))
    hit, = result["evidence"]["passages"]
    assert hit["start"] > 6000 and text[hit["start"]:hit["end"]] == hit["excerpt"] == answer
    assert "interruption" in hit["matched"]
    parent, chapter = hit["section"]
    assert chapter["start"] == text.index("## [Caldera]") and chapter["end"] == text.index("## Meridian")
    assert parent["title"] == "Storage" and parent["end"] == len(text)
    assert "unmatched_terms" not in hit and "additional" not in hit
    assert main(["research", q, "--brief"]) == 0
    brief = capsys.readouterr().out.strip()
    assert brief == render_brief(result) == research(q, brief=True)
    assert "Storage › Caldera" in brief and "drain is obstructed" in brief


@pytest.mark.parametrize("body", ["[Menu](#cutoff)", "```python\n# Thermal cutoff\n```",
                                  "<script>Thermal cutoff</script>", ""])
def test_empty_section_does_not_borrow_a_neighbours_condition(body):
    text = f"## Tira-X\n\n{body}\n\n## Tira-Y\n\nThermal cutoff is not supported."
    assert passage(text, "Tira-X thermal cutoff") == {"error": "section_without_prose"}


def test_sibling_gaps_and_reference_destinations():
    text = ("Atlas\n=====\n\nSupports [three modes](#thermal-cutoff).\n\n"
            "Boreal\n======\n\nThermal cutoff is not supported.")
    p = passage(text, "Atlas thermal cutoff")
    assert p["unmatched_terms"] == ["cutoff", "thermal"]
    assert p["section"][-1]["title"] == "Atlas" and not p["matched"]


def test_comparison_and_extra_stay_inside_requested_section(monkeypatch):
    q = "Atlas parallel export"
    claim = "Atlas supports parallel export in all modes."
    limit = "Atlas parallel export requires a separate disk."
    wrong = "Boreal does not support parallel export."
    text = "## Atlas\n\n### Capability\n\n" + claim + "\n\n### Qualification\n\n" + limit + "\n\n## Boreal\n\n" + wrong
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=text, meta={"final_url": u}))
    r = dr.deep_research(q, sources=[URL])
    for role, expected in [("capability", claim), ("qualification", limit)]:
        p = r["evidence"]["applicability"][role]
        assert p["excerpt"] == text[p["start"]:p["end"]] == expected
    assert wrong not in render_brief(r)


def test_generic_heading_cannot_hide_an_explicit_answer():
    text = "# Storage\n\nAbout our company.\n\n# Notes\n\nCaldera storage interruptions can last a day."
    p = passage(text, "Caldera storage interruption")
    assert p["section"][-1]["title"] == "Notes" and "a day" in p["excerpt"]


def test_counts_and_dates_leave_relevant_sources_visible():
    t = "# Storage\n\nCaldera storage interruptions occur."
    p = passage(t, "Caldera storage 2026")
    assert p["unmatched_terms"] == ["2026"] and "Caldera" in p["excerpt"]
    assert "5" in passage(t, "Caldera storage interrupted 5 times")["unmatched_terms"]
    full = t + "\n\n# Notes\n\nCaldera storage 2026 rules."
    assert passage(full, "Caldera storage 2026")["section"][-1]["title"] == "Notes"


@pytest.mark.parametrize("version", ["2", "2.0", "2.1.4"])
def test_complete_version_labels(version):
    for given, printed in [(version, "v" + version), ("v" + version, version)]:
        p = passage(f"# Atlas {printed}\n\nThermal cutoff works.", f"Atlas {given} thermal cutoff")
        assert p["section"][0]["title"] == "Atlas " + printed and "unmatched_terms" not in p
    assert "error" in passage("# Atlas 2.0rc1\n\nThermal cutoff works.", f"Atlas {version} thermal cutoff")
    assert "error" in passage(f"# Atlas {version}\n\nThermal cutoff works.", "Atlas 2.0rc1 thermal cutoff")


def test_parent_with_shorter_name_and_other_chapter_with_full_identity():
    t = "# Tira\n\n## Tira-X\n\nThermal cutoff works."
    assert passage(t, "Tira-X thermal cutoff")["excerpt"] == "Thermal cutoff works."
    t = "# Tira-Y\n\nThermal cutoff works.\n\n# Notes\n\nTira-X thermal cutoff needs calibration."
    assert passage(t, "Tira-X thermal cutoff")["excerpt"].startswith("Tira-X")


@pytest.mark.parametrize("wanted,other", [
    ("Tira-X", "Tira-Y"), ("Tira-X", "Tira"), ("Foo.X", "Foo.Y"),
    ("Atlas 2.0", "Atlas 1.0"), ("Atlas 2.0", "Atlas"), ("Atlas 2", "Atlas 1"),
    ("Atlas 2", "Atlas 1.0"), ("Atlas 2", "Atlas v1"), ("Atlas v2", "Atlas 1"),
    ("Atlas 2.1", "Atlas 2.10"), ("Atlas 2", "Atlas 2.1"),
])
def test_wrong_identity_gap_identifies_only_affected_source(monkeypatch, wanted, other):
    pages = {URL: f"## {other}\n\nA thermal cutoff is not supported.",
             URL + "/two": f"## {wanted}\n\nA thermal cutoff is supported."}
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=pages[u], meta={"final_url": u}))
    r = dr.deep_research(wanted + " thermal cutoff", sources=list(pages))
    assert r["evidence"]["passage_errors"] == [{"url": URL, "reason": "section_identity_mismatch"}]
    assert r["evidence"]["passages"][0]["url"] == URL + "/two"
    assert "[1] 章节对象或版本" in render_brief(r) and "[2] 章节对象或版本" not in render_brief(r)


def test_shared_topics_cannot_hide_conditions_elsewhere(monkeypatch):
    body = ("# Tools\n\n## Unix threads\n\nUnix supports worker threads on all devices.\n\n"
            "## Restrictions\n\nUnix worker threads require a dedicated processor.")
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=body, meta={"final_url": u}))
    r = dr.deep_research("Unix worker threads", sources=[URL])
    assert "processor" in r["evidence"]["applicability"]["qualification"]["excerpt"]


@pytest.mark.parametrize("target", ["Caldera", "Atlas 2.0"])
def test_nested_object_scope(monkeypatch, target):
    claim = f"{target} supports parallel storage."
    wrong = "Meridian does not support parallel storage."
    body = f"# Storage\n\n## {target}\n\n{claim}\n\n## Meridian\n\n{wrong}"
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=body, meta={"final_url": u}))
    r = dr.deep_research(target + " parallel storage", sources=[URL])
    assert not r["evidence"].get("applicability") and wrong not in render_brief(r)
    assert claim in render_brief(r)


def test_complementary_paragraphs_and_chinese_boundaries():
    text = "## 海岸测站\n\n冬季积雪会覆盖传感器。\n\n标定必须使用同一只时钟。\n\n## 山顶测站\n\n积雪标定与海岸无关。"
    p = passage(text, "海岸测站 积雪 标定")
    assert "unmatched_terms" not in p
    assert p["section"][-1]["title"] == "海岸测站"
    for item in (p, p["additional"]):
        assert text[item["start"]:item["end"]] == item["excerpt"]
        assert item["end"] <= text.index("## 山顶")


def test_empty_book_heading_does_not_hide_explicit_paragraph_in_real_chapter(monkeypatch):
    q = "browser contour map layers with PeakAtlas"
    answer = "The PeakAtlas map supports contour layers in local units."
    text = "# PeakAtlas guide\r\n\r\n# Getting started\r\n\r\n" + answer
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=text, meta={"final_url": u}))
    data = json.loads(research(q, sources=[URL], max_reads=1))
    assert len(data["evidence"]["passages"]) == 1
    item = data["evidence"]["passages"][0]
    assert item["unmatched_terms"] == ["browser"]
    assert [h["title"] for h in item["section"]] == ["Getting started"]
    assert item["section"][0]["start"] == text.index("# Getting started")
    assert text[item["start"]:item["end"]] == item["excerpt"] == answer
    assert data["research"]["entailment"] == "unverified_without_model"
    assert data["research"]["anchors"][0]["excerpt"] == answer
    assert "browser" in render_brief(data)


def test_cjk_book_title_is_not_silently_converted_to_a_chapter_claim():
    text = "# 星桥\n\n# 导读\n\n星桥可开启海图。"
    p = passage(text, "星桥 海图 离线")
    assert p["unmatched_terms"] == ["离线"]
    assert p["section"][0]["title"] == "导读" and p["excerpt"] == "星桥可开启海图。"


@pytest.mark.parametrize("body", [
    "Another atlas has contour map layers.",
    "PeakAtlas is a mapping tool.",
    "PeakAtlas supports contour maps.\n\nOther software displays more layers.",
    "See [PeakAtlas supports contour map layers](https://other.example/details).",
    "See [Details](https://other.example/PeakAtlas/contour/map/layers).",
    "~~~\nPeakAtlas supports contour map layers.\n~~~",
])
def test_partial_locator_needs_the_actual_subject_and_available_cues_in_one_body(body):
    text = "# PeakAtlas\n\n# Another guide\n\n" + body
    assert passage(text, "PeakAtlas contour map layers browser") == {"error": "section_without_prose"}


@pytest.mark.parametrize("identity", ["Atlas 2.0", "Tira-X", "Atlas 2"])
def test_empty_versioned_chapter_cannot_lend_identity_to_a_partial_neighbour(identity):
    text = f"# {identity}\n\n# Another guide\n\n{identity} supports contour map layers."
    assert passage(text, identity + " contour map layers browser") == {"error": "section_without_prose"}


@pytest.mark.parametrize("text", [
    "# PeakAtlas\n\n# Other\n\n[PeakAtlas map layers][1]\n\n[1]: https://other.example/",
    '# PeakAtlas\n\n# Other\n\n<a href="/go">PeakAtlas map layers</a>',
    "# Other\n\nPeakAtlas supports map layers.\n\n## PeakAtlas",
    "# Other\n\nPeakAtlas supports map layers.\n\n# PeakAtlas",
    "## PeakAtlas\n\n## Other\n\nPeakAtlas supports map layers.",
    "# Other\n\n## PeakAtlas\n\n# Start\n\nPeakAtlas supports map layers.",
    "# PeakAtlas\n\n# Foreword\n\n# About\n\nPeakAtlas supports map layers.",
    "# PeakAtlas\n\n# Foreword\n\n## Other\n\nPeakAtlas supports map layers.",
])
def test_empty_header_fallback_has_no_scope_outside_immediate_chapter_prose(text):
    assert passage(text, "PeakAtlas map layers browser") == {"error": "section_without_prose"}


@pytest.mark.parametrize("text", [
    "See https://other.example/PeakAtlas/contour/map/layers",
    "See www.other.example/PeakAtlas/contour/map/layers",
])
def test_plain_chapter_never_uses_a_url_as_the_only_material(text):
    p = passage("# PeakAtlas\n\n# Start\n\n" + text, "PeakAtlas contour map layers browser")
    assert p == {"error": "section_without_prose"}


@pytest.mark.parametrize("body, tail", [
    ("PeakAtlas has contour map layers.", "\n\n# Contour"),
    ("PeakAtlas has a contour map layer.", ""),
    ("PeakAtlas has a contour map layer.", "\n\n# Contour"),
])
def test_later_empty_header_does_not_hijack_the_first_chapter(body, tail):
    p = passage("# PeakAtlas\n\n# Start\n\n" + body + tail, "PeakAtlas contour map layers browser")
    assert p["excerpt"] == body and p["unmatched_terms"] == ["browser"]
    assert p["section"][-1]["title"] == "Start"
