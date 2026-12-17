"""Reading hints must not displace or reorder original matches."""
from unittest.mock import MagicMock

import pytest

from wsc.search.brief import render_brief
from wsc.store.pdf_passage import locate


def lookup(*pages):
    doc = []
    for raw in pages:
        sheet = MagicMock()
        sheet.get_textpage.return_value.get_text_bounded.return_value = raw
        doc.append(sheet)
    return locate(doc, "Recall", None, "full")


def test_preserve_all_offsets_and_show_purpose():
    pages = ["Recall outcomes\nFirst author", "2. Recall and other results\r\n2.1. Recall\r\nText",
             "Task #8: Recall Details", "Recall procedure\nFirst, select a subset.",
             "Model (Recall)\nModel (Precision)\nTable 7: results"]
    r = lookup(*pages)
    assert [m["page"] for m in r["matches"]] == [1, 2, 2, 3, 4, 5]
    assert {k: v["match"] for k, v in r["reading"].items()} == dict(section=2, task=3, procedure=4, comparison=5)
    for cue in r["reading"].values():
        hit = r["matches"][cue["match"]]
        text = pages[hit["page"] - 1]
        assert cue["marker"] in text[cue["start"]:cue["end"]]
        assert hit["excerpt_start"] <= cue["start"] < cue["end"] <= hit["excerpt_end"]
    url = "https://example.org/paper"
    pdf = dict(**r, url=url, excerpt=r["markdown"])
    d = dict(query="Recall", rounds=[], failed_fetches=[], citations=[dict(index=1, url=url, title="Paper")],
             evidence=dict(passages=[], discoveries=[], gaps=[], unread=[], pdf=pdf,
                           direct=[dict(url=url, basis="verified_version")]))
    brief = render_brief(d)
    assert "Table 7" in brief and "2.1" in brief and "第 2 页" in brief
    assert all(f"#page={p}" in brief for p in range(1, 6))


@pytest.mark.parametrize("pages", [
    ["Recall as a plain term.", "Recall as another mention."],
    ["2. Recall", "4. Recall"],
    ["2. Recall ........ 21", "More Recall"],
    ["See Recall\nTable 2: something else", "Recall"],
    ["Recall ends here. Procedure elsewhere", "Recall"],
    ["1. Recall", "Recall " * 9],
    ["1. Recall"],
])
def test_ambiguous_or_missing_markers_stay_unranked(pages):
    r = lookup(*pages)
    assert r["ok"] and "reading" not in r
