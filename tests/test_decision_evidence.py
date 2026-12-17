import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.history import _points
from wsc.search.qualifications import decision_note
from wsc.surfaces.mcp_search import research

URL = "https://manual.example/Atlas"
INTRO = "# Atlas\n\nAtlas supports exporting project drawings."
ALERT = "Atlas cannot export all editable layers."
DOC = INTRO + "\n\nWarning\n\n" + ALERT


def note(text, q="Atlas 导出图纸"):
    return decision_note({"url": URL, "markdown": text}, q)


def test_witnesses_and_history(monkeypatch):
    dr = importlib.import_module("wsc.search.deep_research")
    calls = []

    def fetch(url, **kwargs):
        assert kwargs["respect_robots"]
        calls.append(url)
        return Page(status=200, url=url, markdown=DOC, title="Atlas", meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: {"ok": True, "results": [{"url": URL}]})
    d = json.loads(research("Atlas 导出图纸", rounds=1))
    n = d["evidence"]["decision_note"]
    assert calls == [URL] and n["signal"] == "completeness"
    for key in ("context", "marker", "qualification"):
        p = n[key]
        assert p["url"] == URL and DOC[p["start"]:p["end"]] == p["excerpt"]
    assert n["qualification"]["excerpt"] == ALERT
    assert ALERT in render_brief(d) and "一项也不能漏" in render_brief(d)
    assert (URL, "qualification", "atlas", n["qualification"]) in list(_points(d["evidence"]))


@pytest.mark.parametrize("text", [
    "~~~\n" + DOC + "\n~~~",
    DOC.replace("Warning", "## Other\n\nWarning"),
    DOC.replace("Warning", "Warning\n\n~~~\n") + "\n~~~",
    DOC.replace(ALERT, "Neptune cannot export all editable layers."),
    DOC.replace(ALERT, "[Atlas cannot export all layers](https://elsewhere.example/)"),
    DOC.replace(ALERT, "Atlas supports layer export."),
    DOC.replace(ALERT, "## Next\n\n" + ALERT),
    DOC.replace("Warning", "Warning\n\n> Other people report the following."),
    DOC.replace("Warning", "Warning\n\n" + "A" * 920),
])
def test_no_warning_inference(text):
    assert note(text) is None


@pytest.mark.parametrize("q", ["Atlas v2", "Atlas 2.1", "Atlas -export", "Atlas OR Neptune", "Atlas.import"])
def test_scope(q):
    assert note(DOC, q) is None


def test_other_formats():
    d = note(DOC.replace(ALERT, "Only use Atlas with files from trusted sources.").replace("\n", "\r\n"))
    assert d["signal"] == "source_trust"
    d = note("# 蜂巢\n\n蜂巢提供同步文件与目录的功能。\n\n警告\n\n蜂巢必须在同一台主机上才能工作。", "蜂巢 同步")
    assert d["signal"] == "prerequisite"
    d = note("# Atlas\n\nAtlas.export()[¶](#atlas.export)\n\nCaution\n\nNever proceed without checking the data.")
    assert d["signal"] == "precaution"
    assert note(DOC.replace("Atlas supports", "Other supports")) is None


def test_after_code_requires_the_heading_name_in_the_warning():
    text = "# Atlas — containers\n\n~~~\nexample\n~~~\n\nWarning\n\nLoading Atlas from an untrusted source is insecure."
    result = note(text)
    assert result["context_type"] == "heading" and result["signal"] == "source_trust"
    assert result["context"]["excerpt"] == "# Atlas — containers"
    assert note(text.replace("Loading Atlas", "Loading Neptune")) is None
    assert note(text.replace("Warning", "## Neptune\n\nWarning")) is None
