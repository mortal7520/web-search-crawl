"""A verbatim substring may give the opposite advice without its surrounding sentence."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.aliases import locate_title
from wsc.search.brief import passage, render_brief
from wsc.surfaces import mcp_search as mcp
from wsc.surfaces.cli import main

URL = "https://station.example/instructions"
TERM = "turbine generator"
SENTENCE = "An operator must not\nstart the turbine generator while the alarm is active."
TEXT = "Another species was studied.\n" + SENTENCE + "\nAdditional notes follow."


@pytest.fixture
def reads(monkeypatch):
    log = []
    engine = importlib.import_module("wsc.search.deep_research")
    monkeypatch.setenv("WSC_MCP_TRANSPORT", "stdio")
    monkeypatch.setattr(mcp, "_sessions", {})

    def fetch(url, **kw):
        assert url == URL and kw["respect_robots"]
        log.append(url)
        return Page(url=url, status=200, markdown=TEXT, meta={"final_url": url})

    monkeypatch.setattr(engine, "fetch", fetch)
    monkeypatch.setattr(engine, "federated_search", lambda *a, **kw: pytest.fail("closed source"))
    return log


def test_ordinary_outputs_preserve_meaning_and_raw_offsets(reads, capsys):
    assert main(["research", TERM, "--need", TERM, "--source", URL, "--max-reads", "1",
                 "--cognition", "off"]) == 0
    cli = json.loads(capsys.readouterr().out)
    direct = json.loads(mcp.research(TERM, sources=[URL], max_reads=1, needs=[TERM]))
    assert cli["research"] == direct["research"] and reads == [URL, URL]
    r = cli["research"]
    assert r["entailment"] == "unverified_without_model" and not r["claims"]
    points = r["anchors"] + cli["evidence"]["passages"]
    assert points and all(p["excerpt"] == TEXT[p["start"]:p["end"]] == SENTENCE for p in points)
    assert SENTENCE.replace("\n", " ") in render_brief(cli)


def test_review_and_reader_receive_the_context_of_a_short_proposal(reads):
    def advance(data, proposal=None):
        return json.loads(mcp.research_step(data["research_id"], data["continuation"], proposal))

    first = json.loads(mcp.research_start(TERM, sources=[URL], needs=[TERM], max_reads=1))
    message = advance(first)
    anchor = message["request"]["arguments"]["artifact_chunk"]["anchors"][0]
    assert anchor["excerpt"] == SENTENCE
    fragment = SENTENCE.split("\n")[1]
    misleading = "The operator is required to start the turbine."
    review = advance(message, [dict(anchor_id=anchor["anchor_id"], quote=fragment, statement=misleading,
                                    relation="supports", inferred=False)])
    graph = review["request"]["arguments"]["verified_graph"]
    assert graph["proposals"][0]["quote"] == fragment
    assert graph["quote_context"][anchor["anchor_id"]] == SENTENCE
    done = advance(review, {"reviews": [], "findings": []})["result"]
    claim, = done["research"]["claims"]
    assert TEXT[claim["start"]:claim["end"]] == fragment
    assert claim["state"] == "candidate"
    brief = render_brief(done)
    assert misleading not in brief and "未核实" in brief and "候选" in brief
    assert not any(line.endswith("  " + fragment) for line in brief.splitlines())
    assert f"字符 {claim['start']}–{claim['end']}" in brief
    assert f"must not 【{fragment}】" in brief
    assert reads == [URL]


@pytest.mark.parametrize("raw,term", [
    ("Calibration is permitted only\nwhen both valves are open.", "Calibration"),
    ("1. This operation must never\r\n   be used outdoors in the rain.", "outdoors"),
    ("禁止在电缆未断开的情况下\r\n启动循环水泵。", "循环水泵"),
    ("L'essai n'est pas\nrecommandé pour les enfants.", "recommandé"),
])
def test_context_spans_list_item_and_multilingual_soft_wraps(raw, term):
    text = "# Topic\n\n" + raw + "\n\n## Other\n\nNever cite this."
    for p in (locate_title(text, term, exact=True, whole=True), passage(text, term)):
        assert p and p["excerpt"] == text[p["start"]:p["end"]] == raw


@pytest.mark.parametrize("before,after", [
    ("Unrelated.\n", ".\nDifferent advice."),
    ("Avoid this\n\n", "\n\nexcept in cold weather."),
    ("1. Avoid this\n2. ", "\n3. Or never."),
    ("# Warning\n", "\n## Method"),
    ("Stop here  \n", "  \nnext line"),
    ("Stop here\\\n", "\\\nnext line"),
    ("~~~\nBefore\n", "\nAfter\n~~~"),
    ("[Navigation](/go)\n", "\n[Elsewhere](/more)"),
])
def test_never_join_other_blocks_or_a_link_menu(before, after):
    text = before + TERM + after
    p = locate_title(text, TERM, exact=True, whole=True)
    assert p["excerpt"] == text[p["start"]:p["end"]]
    assert p["excerpt"].removeprefix("2. ").rstrip(" \\") == TERM + ("." if after.startswith(".") else "")


def test_long_source_stays_bounded_and_link_only_stays_unusable():
    text = "filler\n" * 5000 + TERM + "\nmore words" * 5000
    found = locate_title(text, TERM, exact=True, whole=True)
    assert TERM in found["excerpt"] and len(found["excerpt"]) <= 600
    nav = "Do not act on\n[turbine generator](https://example.org/tools)\nMore information."
    assert locate_title(nav, TERM, exact=True, whole=True)["link_only"]


@pytest.mark.parametrize("count", [451, 463])
def test_scoped_chunks_retain_both_ends_without_crossing_a_heading(count):
    sentence = "It must not\nstart under pressure."
    text = "# Turbine generator\n\n" + "x" * count + ". " + sentence + "\n\n# Reserve unit\n\nAlways start."
    point = passage(text, "Turbine generator start pressure")
    assert point["section"][-1]["title"] == "Turbine generator"
    assert sentence in point["excerpt"] == text[point["start"]:point["end"]]
    assert "Reserve unit" not in point["excerpt"]


def test_context_never_adds_a_credential_to_an_otherwise_clean_point():
    text = "See https://tools.example/?token=synthetic_value for\n" + TERM + " inspection."
    for p in (locate_title(text, TERM, exact=True, whole=True), passage(text, TERM)):
        assert "synthetic_value" not in p["excerpt"] and TERM in p["excerpt"]


@pytest.mark.parametrize("prefix", ["[Pump](/x)\n" * 10, "Pump\n\n" * 10, "# Pump\n" * 10])
def test_navigation_short_lines_cannot_use_up_the_prose_budget(prefix):
    body = "Never start the auxiliary\nPump."
    found = passage(prefix + "\n" + body, "Pump")
    assert found and found["excerpt"] == body


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_short_sentences_do_not_trigger_repeated_parses_or_hide_later_context(monkeypatch, eol):
    brief = importlib.import_module("wsc.search.brief")
    expand, calls = brief.prose_span, []

    def counted(*args):
        calls.append(args[1])
        return expand(*args)

    monkeypatch.setattr(brief, "prose_span", counted)
    body = "Never start the auxiliary" + eol + "Pump."
    found = passage(("Pump." + eol) * 13500 + body, "Pump")
    assert found and found["excerpt"] == body and len(calls) <= 3


def test_crlf_and_large_paragraph_keep_the_nearby_boundary():
    text = "Prior condition.\r\nNever start the motor.\r\nAnother instruction."
    point = locate_title(text, "motor", exact=True, whole=True)
    assert point["excerpt"].rstrip() == "Never start the motor."
    text = "other notes\n" * 80 + "Do not\nstart the turbine generator when wet."
    point = locate_title(text, TERM, exact=True, whole=True)
    assert point["excerpt"].endswith("Do not\nstart the turbine generator when wet.")
    assert point["excerpt"] == text[point["start"]:point["end"]] and len(point["excerpt"]) <= 600


def test_clipped_provider_context_cannot_promote_a_proposal(monkeypatch):
    engine = importlib.import_module("wsc.search.deep_research")
    text = "Starting the turbine is permitted." + " Further details." * 80 + " Except on site."
    # Supply a valid larger extractor window, not a forged quote or position.
    monkeypatch.setattr("wsc.search.observation.passage", lambda *a: dict(start=0, end=len(text),
                                                                          excerpt=text, matched=["turbine"]))
    monkeypatch.setattr(engine, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=text,
                                                              meta={"final_url": u}))
    monkeypatch.setenv("WSC_MCP_TRANSPORT", "stdio")
    monkeypatch.setattr(mcp, "_sessions", {})

    def send(row, proposal=None):
        return json.loads(mcp.research_step(row["research_id"], row["continuation"], proposal))

    step = send(json.loads(mcp.research_start("turbine", sources=[URL], max_reads=1)))
    a = step["request"]["arguments"]["artifact_chunk"]["anchors"][0]
    assert a["context_truncated"] and a["excerpt"] == text[:1200]
    step = send(step, [{"anchor_id": a["anchor_id"], "statement": "Always permitted.", "relation": "supports",
                       "quote": "Starting the turbine is permitted.", "inferred": False}])
    graph = step["request"]["arguments"]["verified_graph"]
    assert graph["proposals"][0]["context_truncated"] and graph["quote_context"][a["anchor_id"]] == text[:1200]
    result = send(step, dict(reviews=[dict(claim_id="C1", entailment="supported",
                                          applies=True, reason="The first line says so.")], findings=[]))["result"]
    claim, = result["research"]["claims"]
    assert claim["state"] == "candidate" and "judged_by" not in claim
    assert result["research"]["anchors"][0]["excerpt"] == text
    assert "语境不完整" in render_brief(result)
