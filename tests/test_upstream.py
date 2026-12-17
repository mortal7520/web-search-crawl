"""Named-project recovery through real provider, ranking and research boundaries."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search import providers
from wsc.search.brief import render_brief

dr = importlib.import_module("wsc.search.deep_research")
QUERY = "InkMill paper conversion"
BASE = "https://github.com/"
ROOT = "authors/InkMill"
WRAPPER = "others/inkmill-ui"


@pytest.fixture
def gh(monkeypatch):
    calls = []
    replies = [[WRAPPER], ["extra/ink", ROOT]]

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs["timeout"]))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        rows = [{"fullName": n, "url": BASE + n, "isFork": n.startswith("fork/")} for n in reply]
        return 0, json.dumps(rows).encode(), b""

    monkeypatch.setattr(providers, "find_bin", lambda *args: "gh.exe")
    monkeypatch.setattr(providers, "run_cmd", run)
    monkeypatch.setattr(dr, "search_ddgs", lambda *args, **kw: [])
    monkeypatch.setattr(dr, "rerank", lambda q, rows, **kw: (rows[::-1], "reverse"))
    return calls, replies


@pytest.mark.parametrize("limit", [1, 6])
def test_keep_question_and_reserve_named_result(gh, limit):
    calls, _ = gh
    result = dr.federated_search(QUERY, limit=limit, platform="github")
    assert len(calls) == 2 and 0 < calls[1][1] <= calls[0][1] <= 15
    assert all(cmd[-4:] == ["--", *QUERY.split()] for cmd, _ in calls)
    assert "--match" not in calls[0][0] and "--match" in calls[1][0]
    hit = result["results"][0]
    assert hit["url"] == BASE + ROOT and hit["match_scope"].endswith("readme")
    assert hit["repo_match"] == "name" and result["count"] == min(limit, 2)


@pytest.mark.parametrize("q", ['"InkMill" paper', "InkMill in:name", "InkMill -python", "InkMill OR paper",
                               "InkMill site:github.com", "dev/InkMill paper", "paper conversion"])
def test_respect_qualifiers_and_generic_search(gh, q):
    calls, _ = gh
    assert providers.search_github(q, 3)[0]["title"] == WRAPPER and len(calls) == 1


@pytest.mark.parametrize("secondary", [TimeoutError(), [], ["other/InkMillX"], ["fork/InkMill"]])
def test_optional_search_cannot_erase_primary(gh, secondary):
    _, replies = gh
    replies[1] = secondary
    assert providers.search_github(QUERY, 1)[0]["title"] == WRAPPER


def test_existing_result_no_extra_search(gh):
    calls, replies = gh
    replies[0].append(ROOT)
    assert providers.search_github(QUERY, 3)[0]["title"] == ROOT
    assert len(calls) == 1


@pytest.mark.parametrize("indexed", [True, False])
def test_linked_namesake_requires_second_hit_and_read(gh, monkeypatch, indexed):
    calls, replies = gh
    replies[1] = ["someone/other"]
    replies.append(["stranger/InkMill", ROOT] if indexed else ["stranger/InkMill"])
    reads = []

    def read(url, **kw):
        assert kw["respect_robots"] and kw["engine"] == "http"
        reads.append(url)
        link = BASE + ROOT
        text = f"The converter uses [InkMill]({link}) for its paper model."
        return Page(url=url, status=200, markdown=text if url.endswith(WRAPPER) else "InkMill paper model.",
                    links=[link, BASE + "new/unrequested"], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(QUERY, platform="github", max_fetch=1)
    assert calls[-1][0][-3:] == ["--", "InkMill", "in:name"]
    assert not data["evidence"]["direct"]
    assert reads == [BASE + WRAPPER] + ([BASE + ROOT] if indexed else [])
    if indexed:
        assert data["evidence"]["discoveries"][0]["to"] == BASE + ROOT
        assert "上游身份待核" in render_brief(data)
    else:
        assert not data["evidence"]["discoveries"] and "同名候选" not in render_brief(data)


@pytest.mark.parametrize("primary", [["fork/InkMill"], [WRAPPER, "alt/inkmill-app"]])
def test_non_fork_alternatives_survive_full_primary(gh, primary):
    calls, replies = gh
    replies[:] = [primary, [ROOT, "other/InkMill"]]
    limit = 2 if primary[0].startswith("fork/") else 3
    rows = providers.search_github(QUERY, limit)
    assert len(calls) == 2
    assert [r["title"] for r in rows if r.get("repo_match")] == [ROOT, "other/InkMill"]


def test_keep_an_original_hit_when_namesakes_overflow(gh):
    _, replies = gh
    replies[:] = [[WRAPPER, "others/inkmill-sdk"], [ROOT, "other/InkMill"]]
    assert [r["title"] for r in providers.search_github(QUERY, 2)] == [ROOT, WRAPPER]


def test_readme_can_reveal_the_project_family(gh):
    _, replies = gh
    replies[:] = [[], ["someone/docling-ui", "team/docling"]]
    rows = providers.search_github("Docling document conversion", 1)
    assert rows[0]["title"] == "team/docling" and rows[0]["repo_match"] == "name"


def test_old_link_is_not_proof_of_a_transfer(gh, monkeypatch):
    _, replies = gh
    replies[1] = []
    replies.append(["other/InkMill", ROOT, "authors/inkmill-library"])
    old = BASE + "former/InkMill"

    def read(url, **kw):
        assert url in (BASE + WRAPPER, BASE + ROOT)
        if url.endswith(WRAPPER):
            return Page(url=url, status=200, markdown=f"Paper model uses [InkMill]({old})",
                        links=[old], meta={"final_url": url})
        return Page(url=url, status=200, markdown="InkMill supports paper conversion", meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(QUERY, platform="github", max_fetch=1)
    assert [c["url"] for c in data["citations"]] == [BASE + WRAPPER, BASE + ROOT]
    assert not data["evidence"]["direct"] and not data["evidence"]["discoveries"]
    assert old in render_brief(data) and "地址关系未核实" in render_brief(data)


def test_do_not_drop_a_version_to_follow_a_link(gh, monkeypatch):
    calls, replies = gh
    replies[1] = []

    def read(url, **kw):
        return Page(url=url, status=200, markdown="See the InkMill paper converter",
                    links=[BASE + ROOT], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    dr.deep_research(QUERY + " v2.1", platform="github", max_fetch=1)
    assert all("v2.1" in cmd for cmd, _ in calls)


def test_wrong_namesake_does_not_block_corroborated_project(gh, monkeypatch):
    calls, replies = gh
    replies[:] = [[WRAPPER, "other/InkMill"], [ROOT]]
    reads = []

    def read(url, **kw):
        reads.append(url)
        link = BASE + ROOT
        return Page(url=url, status=200, markdown=f"Paper conversion uses [InkMill]({link})",
                    links=[link] if url.endswith(WRAPPER) else [], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(QUERY, platform="github", max_fetch=2)
    assert BASE + ROOT in reads and calls[-1][0][-1] == "in:name"
    assert data["evidence"]["discoveries"][0]["to"] == BASE + ROOT


def test_ambiguous_families_do_not_prove_a_transfer():
    hits = [{"url": BASE + name, "source": "gh_cli"} for name in
            [ROOT, "other/InkMill", "authors/InkMill-py", "other/InkMill-rs"]]
    assert not dr._linked_projects(hits, "InkMill", [BASE + "legacy/InkMill"])


def test_later_family_hint_preserves_both_search_route_and_unverified_link(gh, monkeypatch):
    _, replies = gh
    # Two different namesakes, first read points to a third, earlier address.
    replies[:] = [[ROOT, "other/InkMill"], [ROOT, "authors/InkMill-rs"]]
    old = BASE + "former/InkMill"

    def read(url, **kw):
        return Page(url=url, status=200, markdown=f"Paper model uses [InkMill]({old})",
                    links=[old], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(QUERY, platform="github", max_fetch=1)
    assert data["citations"][1]["url"] == BASE + ROOT
    route = data["citations"][1]["discovery"]
    assert route["round"] == 1 and route["query"] == QUERY
    assert route["unresolved_links"] == [old] and old in render_brief(data)
    assert not data["evidence"]["discoveries"]


def test_repeat_name_from_empty_primary_merges_by_url(gh):
    _, replies = gh
    replies[:] = [[], [ROOT, "other/InkMill", ROOT]]
    rows = providers.search_github(QUERY, 3)
    assert [r["title"] for r in rows] == [ROOT, "other/InkMill"]
    assert all(r["repo_match"] == "name" and "match_scope" in r for r in rows)


def test_navigation_and_topic_pages_are_not_repository_evidence(gh, monkeypatch):
    calls, replies = gh
    replies[:] = [[ROOT], [ROOT, "authors/InkMill-rs"]]
    topic = BASE + "topics/inkmill"
    nav = BASE + "unrelated/InkMill"

    def read(url, **kw):
        return Page(url=url, status=200, markdown=f"Read the [topic page]({topic}) for paper conversion.",
                    links=[topic, nav], meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(QUERY, platform="github")
    assert len(calls) == 1 and len(data["citations"]) == 1
    assert "unresolved_links" not in data["citations"][0]["discovery"]
