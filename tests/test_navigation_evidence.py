"""A menu heading among links is not evidence that a document answers the question."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.aliases import locate_title
from wsc.search.brief import passage
from wsc.search.cognition import Cognition, UNVERIFIED
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URL = "https://handbook.example/guides/desktop"
MENU = ("* Setup\n\n  * [First steps](/setup)\n  * [Settings](/setup/settings)\n"
        "  * Container FAQ\n  * [Migration](/updates)\n  * [Advanced](/options)\n\n")
BODY = "## Desktop setup\n\nLaunch the installer, then choose your language."


def serve(monkeypatch, body):
    def read(url, **opts):
        assert url == URL and opts["respect_robots"]
        return Page(url=url, status=200, markdown=body, meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)


def test_menu_caption_never_fills_a_requirement_or_reaches_the_host(monkeypatch):
    serve(monkeypatch, MENU + BODY)
    runner = dr.deep_research("Container", sources=[URL], needs=["Container"], cognition=Cognition(hosted=True))
    next(runner)
    with pytest.raises(StopIteration) as done:
        runner.send(None)
    report = done.value.value["research"]
    assert report["criteria"][0]["state"] == "missing"
    assert not report["claims"] and not report["anchors"]
    assert report["entailment"] == UNVERIFIED


@pytest.mark.parametrize("linebreak", ["\n", "\r\n"])
def test_real_text_after_menu_keeps_physical_coordinates(monkeypatch, linebreak):
    answer = "The container runtime is optional for the personal edition."
    text = (MENU + BODY + "\n\n" + answer).replace("\n", linebreak)
    serve(monkeypatch, text)
    result = json.loads(research("Container", sources=[URL], needs=["container"]))
    report = result["research"]
    assert report["criteria"][0]["state"] == "located"
    assert len(report["reads"]["attempts"]) == 1
    assert report["anchors"]
    for anchor in report["anchors"]:
        assert text[anchor["start"]:anchor["end"]] == anchor["excerpt"] == answer


def test_caption_and_destination_can_still_be_looked_up_as_text():
    text = MENU + BODY
    assert locate_title(text, "Container FAQ", exact=True)["excerpt"].strip() == "* Container FAQ"
    assert locate_title(text, "Migration", exact=True, whole=True)["link_only"]


@pytest.mark.parametrize("source", [
    MENU, "# Real list\n\n" + MENU, "~~~\n" + MENU + "~~~\n\n" + BODY,
    MENU.replace("[Migration](/updates)", "Supported in the browser") + BODY,
    MENU.replace("Container FAQ", "Container support is optional.") + BODY,
])
def test_keep_content_lists_examples_and_no_article_boundary(source):
    m = locate_title(source, "Container", exact=True, whole=True)
    assert m and not m.get("link_only") and "Container" in m["excerpt"]


def test_not_used_as_related_feedback():
    text = MENU + BODY + "\n\nDesktop setup works without an account."
    p = passage(text, "Desktop setup Container")
    assert p["start"] >= len(MENU)
    assert p.get("additional", {}).get("start", len(MENU)) >= len(MENU)


def test_only_link_or_category_cannot_promote_a_topic_in_the_brief(monkeypatch):
    text = MENU.replace("Settings", "Container settings") + BODY
    serve(monkeypatch, text)
    result = json.loads(research("Container", sources=[URL], needs=["Container"]))
    report = result["research"]
    assert report["criteria"][0]["state"] == "link_only"
    assert all(a["role"] == "link_label" for a in report["anchors"])
    assert "section_without_prose" in report["missing"]
    assert not report["claims"] and not report["findings"]
