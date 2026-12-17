import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URL = "https://example.org/manual"
BODY = """# Delivery
## Local export

LUMA can only export one file per worker.

### Preparation
Each worker needs disk space.

## Batch exports

{more}
"""
MORE = "LUMA supports concurrent exports with a coordinator."


@pytest.fixture
def sample(monkeypatch):
    p = Page(url=URL, status=200, markdown=BODY.format(more=MORE), meta={"final_url": URL})
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: p)
    return p


def test_second_scenario_same_manual_different_conditions_and_history(sample):
    q = "LUMA vs VELA export"
    d = json.loads(research(q, sources=[URL], track="new"))
    row, = d["evidence"]["other_scenarios"]
    assert row["subject"] == "LUMA" and row["shared"] == ["export"]
    assert row["heading"]["title"] == "Local export" and row["other_heading"]["title"] == "Batch exports"
    assert row["excerpt"] == MORE == sample.markdown[row["start"]:row["end"]]
    assert row["condition_start"] == d["evidence"]["options"][0]["qualification"]["start"]
    assert "Local export → Batch exports" in render_brief(d)
    assert MORE in research(q, sources=[URL], recall=d["tracking"]["ref"], brief=True)


@pytest.mark.parametrize("prose", [
    "VELA supports concurrent exports.",
    "LUMA and VELA support concurrent exports.",
    "LUMA supports automatic updates.",
    "LUMA supports [updates](https://other.org/export).",
    "~~~\nLUMA supports concurrent exports.\n~~~",
    "# Other section\n## Remote exports\nLUMA supports concurrent exports.",
    "### Remote exports\nLUMA supports concurrent exports.",
])
def test_do_not_cross_subjects_parents_or_code(sample, prose):
    sample.markdown = BODY.format(more=prose)
    d = dr.deep_research("LUMA vs VELA export", sources=[URL])
    assert "other_scenarios" not in d["evidence"]


def test_chinese_sibling(sample):
    sample.markdown = "## 本地导出\n\n甲工具只能导出一个文件。\n\n## 批量导出\n\n甲工具支持通过服务器并行导出多个文件。"
    d = dr.deep_research("甲工具 和 乙工具 导出", sources=[URL])
    row, = d["evidence"]["other_scenarios"]
    assert "导出" in row["shared"] and "服务器" in row["excerpt"]
