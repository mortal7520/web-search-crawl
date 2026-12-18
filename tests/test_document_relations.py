"""A common documentation index is not a licence to ignore body or source reuse."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.comparison import compare_full_pair, compare_sources
from wsc.surfaces.mcp_search import research_start, research_step

dr = importlib.import_module("wsc.search.deep_research")
# Public Markdown response marker on https://www.mintlify.com/docs/ai/markdown-export.
NOTICE = "> ## Documentation Index\n> Fetch the complete documentation index at: <INDEX>\n> Use this file to discover all available pages before exploring further."
LEFT = "https://river.example/docs/water"
RIGHT = "https://vessel.example/storage"
A = "Reservoir drainage depends on the elevation and the slope of the rock below it."
B = "A reservoir can hold excess water until a sensor opens the valve in the morning."


def notice(url, path="/llms.txt"):
    return NOTICE.replace("<INDEX>", "/".join(url.split("/")[:3]) + path) + "\n\n"


def compare(a, b):
    return compare_sources([dict(markdown=s, url=u) for s, u in ((a, LEFT), (b, RIGHT))], [])


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_public_marker_keeps_raw_coordinates_and_different_index_roots(newline):
    heads = [notice(LEFT, "/docs/llms.txt"), notice(RIGHT)]
    heads = [s.replace("\n", newline) for s in heads]
    texts = [heads[0] + A, heads[1] + B]
    same, = compare(*texts)["overlaps"]
    assert same["index_ends"] == [len(h) for h in heads]
    for text, (start, end) in zip(texts, same["shared"], strict=True):
        assert text[start:end].startswith("> ##")
    assert compare_full_pair(*texts) == "text_overlap"


@pytest.mark.parametrize("substitute", [
    "https://other.example/llms.txt", "https://river.example.fake/llms.txt",
    "https://river.example/llms.txt?extra", "https://river.example/llms.txt#frag",
    "http://river.example/llms.txt", "https://river.example:444/llms.txt",
    "https://river.example/NOTllms.txt", "https://river.example/../llms.txt",
    "https://river.example/llms.txt and a warning.",
])
def test_unrecognised_index_url_or_extra_text_is_still_overlap(substitute):
    changed = NOTICE.replace("<INDEX>", substitute) + "\n\n" + A
    pair, = compare(changed, notice(RIGHT) + B)["overlaps"]
    assert "index_ends" not in pair


def test_no_skip_for_a_short_body_a_wrong_page_or_an_unverified_prefix():
    def outcome(left, right, swap=False):
        pages = [dict(markdown=left, url=LEFT), dict(markdown=right, url=RIGHT)]
        return compare_full_pair(left, right, index_pages=pages[::-1] if swap else pages)

    left, right = notice(LEFT) + A, notice(RIGHT) + B
    assert outcome(left, right, swap=True) == "not_compared"
    assert outcome(notice(LEFT) + "x" * 31, right) == "not_compared"
    assert outcome(left.replace("##", "##\\changed"), right) == "not_compared"
    assert outcome(left.replace("##", "##\ud800"), right) == "not_compared"


def step(m, payload=None):
    return json.loads(research_step(m["research_id"], m["continuation"], payload))


def judge(monkeypatch, *, left=A, right=B, first=None, second=None, reverse=False,
          use_header=False, other=RIGHT, links=None, reason="Two original field manuals report on different operations."):
    pages = {LEFT: (first if first is not None else notice(LEFT)) + left,
             other: (second if second is not None else notice(other)) + right}
    order = list(pages)[::-1] if reverse else list(pages)
    calls = []

    def read(url, **opts):
        assert opts["respect_robots"] and opts["exact_url"]
        calls.append(url)
        return Page(url=url, status=200, markdown=pages[url], links=(links or {}).get(url, []),
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("no online discovery"))
    needs = ["Reservoir", "reservoir"]
    if use_header:
        needs.append("Documentation Index")
    m = step(json.loads(research_start("reservoir", sources=order, purpose="compare", needs=needs)))
    for _ in order:
        assert m["request"]["method"] == "extract_claims"
        chunk = m["request"]["arguments"]["artifact_chunk"]
        u = chunk["artifact"]["url"]
        text = ("Documentation Index" if use_header else A) if u == LEFT else B
        anchor = next(a for a in chunk["anchors"] if text in a["excerpt"])
        assert pages[u][anchor["start"]:anchor["end"]] == anchor["excerpt"]
        m = step(m, [dict(anchor_id=anchor["anchor_id"], quote=text, statement=text,
                          relation="supports", inferred=False)])
    assert m["request"]["method"] == "synthesize_delta"
    reviews = [dict(claim_id=x, applies=True, entailment="supported",
                    reason="The quote is taken verbatim from the document.") for x in ("C1", "C2")]
    change = dict(kind="independent_delta", main="C1", additional="C2", before="Check only elevation",
                  changes_decision="Check the valve schedule as well as elevation.", independence=reason)
    result = step(m, dict(reviews=reviews, findings=[change]))["result"]
    assert len(calls) == 2 and set(calls) == set(order)
    assert result["research"]["independence"] == "unverified"
    return result


@pytest.mark.parametrize("reverse", [True, False])
def test_body_decision_does_not_claim_independence_from_a_known_preamble(monkeypatch, reverse):
    result = judge(monkeypatch, reverse=reverse)
    report = result["research"]
    assert len(report["findings"]) == 1
    assert report["pair_checks"] == [dict(citations=[1, 2], result="shared_index_only")]
    assert "共用文档目录提示" in render_brief(result)
    item, = [v for v in report["relations"] if v["kind"] == "text_overlap"]
    assert item["index_ends"] and item["shared"]


@pytest.mark.parametrize("why", ["common_text", "shared_id", "limited_refs", "too_long", "claim_in_header",
                                  "related_host", "body_quote", "unexplained", "material_notice",
                                  "same_link", "cites_partner"])
def test_a_matching_template_never_vouches_for_the_body(monkeypatch, why):
    opts = {}
    if why == "common_text":
        # Exactly 32 normalised characters, not aligned to the legacy 16-character stride.
        line = "0a1b2c3d4e5f6g7h8i9jklmnopqrstuv"
        assert len(line) == 32
        opts.update(left=A+"\nX "+line, right=B+"\nPqr "+line.upper())
    elif why == "same_link":
        opts.update(left=A+" [via](https://t.co/k#1)", right=B+" [cite](https://t.co/k#2)",
                    links={LEFT: ["https://t.co/k#1"], RIGHT: ["https://t.co/k#2"]})
    elif why == "cites_partner":
        opts.update(left=A+" Source ("+RIGHT+")", links={LEFT: [RIGHT]})
    elif why == "shared_id":
        opts.update(left=A+"\ndoi:10.8765/src", right=B+"\nhttps://doi.org/10.8765/SRC")
    elif why == "limited_refs":
        opts.update(left=A+"\n"+" ".join(f"doi:10.1111/a{n}" for n in range(97)))
    elif why == "too_long":
        opts.update(left=A+"\n"+"z"*(95999-len(A)))
    elif why == "claim_in_header":
        opts.update(use_header=True)
    elif why == "related_host":
        opts.update(other="https://mirror.river.example/a")
    elif why == "body_quote":
        opts.update(left=A+"\n"+B)
    elif why == "unexplained":
        opts.update(reason="")
    elif why == "material_notice":
        opts.update(first=notice(LEFT).replace("Index", "Index altered"))
    assert not judge(monkeypatch, **opts)["research"]["findings"]
