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
