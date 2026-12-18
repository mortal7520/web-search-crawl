"""A missing local GitHub login can still yield public repository metadata."""
import importlib
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from wsc.fetch import router
from wsc.kernel.models import Page
from wsc.search import providers
from wsc.search.brief import render_brief

dr = importlib.import_module("wsc.search.deep_research")
NAME = "sky-archive"
HOME = "https://github.com/"
UPSTREAM = "atlas/sky-archive"


def repo(name=UPSTREAM, **flags):
    return dict(dict(full_name=name, html_url=HOME + name, fork=False, private=False,
                     description="Dataset explorer", stargazers_count=12), **flags)


@pytest.fixture
def offline(monkeypatch):
    calls = []
    state = {"rc": 4, "items": [repo()], "status": 200}

    def command(*args, **opts):
        calls.append("gh")
        return state["rc"], b"" if state["rc"] == 4 else b"[]", state.get(
            "err", b"To get started with GitHub CLI, please run:  gh auth login")

    def public(url, **kw):
        calls.append("metadata")
        u = urlsplit(url)
        params = parse_qs(u.query)
        assert u.scheme == "https" and u.netloc == "api.github.com" and u.path == "/search/repositories"
        assert params == {"q": [state.get("query", NAME)], "per_page": ["3"]}
        assert kw["engine"] == "http" and kw["respect_robots"] and kw["exact_url"]
        assert not kw["archive"] and not kw["use_cache"] and not kw.get("private")
        assert not set(k.lower() for k in kw["headers"]) - {"accept", "user-agent"}
        data = json.dumps({"incomplete_results": False, "items": state["items"]})
        return Page(url=url, status=state["status"], markdown=state.get("body", data),
                    meta={"final_url": state.get("final_url", url), "content_type": "application/json"})

    def generic(*args, **kwargs):
        calls.append("ddgs")
        return []

    monkeypatch.setattr(providers, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(providers, "find_bin", lambda *a: "gh.exe")
    monkeypatch.setattr(providers, "run_cmd", command)
    monkeypatch.setattr(router, "fetch", public)
    monkeypatch.setattr(dr, "search_ddgs", generic)
    monkeypatch.setattr(dr, "rerank", lambda q, hits, top_k: (hits[:top_k], {}))
    return calls, state


def lookup(q=NAME, **options):
    return dr.federated_search(q, platform="github", limit=3, cache_ttl=0, **options)


def test_find_public_owner_and_record_transport(offline):
    calls, state = offline
    state["items"] = [repo("other/sky-archive-ui"), repo(), repo("fork/sky-archive", fork=True)]
    result = lookup()
    assert calls == ["gh", "metadata"]
    assert result["source_reports"]["github"]["state"] == "login_required"
    assert result["source_reports"]["github:public"]["accepted"] == 3
    lead = result["results"][0]
    assert lead["url"] == HOME + UPSTREAM and lead["repo_match"] == "name"
    assert lead["source"] == "github:public"
    assert any(r.get("is_fork") for r in result["results"])


def test_preserve_plain_query_and_charge_only_real_reads(offline, monkeypatch):
    calls, state = offline
    state["query"] = "sky archive"

    def read(url, **kw):
        assert kw["respect_robots"] and url == HOME + UPSTREAM
        calls.append("read")
        return Page(url=url, status=200, markdown="Sky Archive offers a searchable public catalogue.")

    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research("sky archive", limit=3, platform="github", rounds=1, max_reads=1)
    assert calls == ["gh", "metadata", "read"]
    assert d["citations"][0]["url"] == HOME + UPSTREAM and d["research"]["entailment"] == "unverified_without_model"


@pytest.mark.parametrize("rc", [0, 1, 2, 8, 124])
def test_no_new_transport_for_ordinary_outcomes(offline, rc):
    calls, state = offline
    state["rc"] = rc
    lookup()
    assert calls == ["gh", "ddgs"]


def test_no_permission_for_implicit_or_skipped_requests(offline):
    calls, _ = offline
    lookup(skip_sources=("github",))
    lookup(skip_sources=("github:public",))
    providers.search_github(NAME, 3, source="firstparty:github")
    cancelled = threading.Event()
    cancelled.set()
    providers.search_github(NAME, 3, cancel_event=cancelled)
    providers.os.environ["GH_HOST"] = "private.example"
    lookup()
    assert calls == ["ddgs", "gh", "ddgs", "gh", "gh", "ddgs"]


@pytest.mark.parametrize("q", ["site:docs.github.com " + NAME, "owner/repo", 'a "title"', "project is:private", "sky OR archive", "x AND y", "sky NOT archive"])
def test_operator_and_scope_inputs_keep_the_existing_route(offline, q):
    calls, _ = offline
    lookup(q)
    assert "metadata" not in calls


@pytest.mark.parametrize("status", [401, 403, 429, 451])
def test_access_limits_are_terminal_for_the_new_route(offline, status):
    calls, state = offline
    state["status"] = status
    result = lookup()
    assert not result["results"] and calls == ["gh", "metadata"]
    assert result["source_reports"]["github:public"]["state"] == "restricted"


def test_only_matching_public_repository_records_survive(offline):
    calls, state = offline
    state["items"] = [repo(private=True), repo(html_url="https://github.com.example/a/b"), repo("other/valid")]
    assert [r["url"] for r in lookup()["results"]] == [HOME + "other/valid"]
    assert calls == ["gh", "metadata"]


@pytest.mark.parametrize("case", [{"body": "not JSON"}, {"body": "{}"}, {"final_url": "https://other.example/"}])
def test_bad_response_preserves_an_honest_failure(offline, case):
    calls, state = offline
    state.update(case)
    result = lookup()
    assert not result["results"] and calls == ["gh", "metadata", "ddgs"]
    assert result["source_reports"]["github:public"]["state"] == "failed"


def test_public_search_is_empty_and_login_is_a_separate_issue(offline):
    calls, state = offline
    state["items"] = []
    result = dr.deep_research(NAME, limit=3, platform="github", rounds=1, max_reads=1)
    assert calls == ["gh", "metadata", "ddgs"]
    assert not result["citations"]
    brief = render_brief(result)
    assert "GitHub CLI 要求登录" in brief and "返回空列表（github:public" in brief


@pytest.mark.parametrize("action,platform", [("project_index", "web"), ("focus", "github")])
def test_no_public_request_on_implicit_search_or_followup(offline, action, platform):
    calls, _ = offline
    plan = SimpleNamespace(task=SimpleNamespace(question=NAME, platform=platform, rounds=[]),
                           request=SimpleNamespace(legacy=False, limit=3))
    step = SimpleNamespace(action=action, query=NAME, sites=(), host="", read_limit=1)
    dr._discover(plan, step, fresh=True)
    assert calls == (["gh"] if action == "project_index" else ["gh", "ddgs"])


def test_partial_reply_keeps_disclosure_even_without_a_description(offline):
    _, state = offline
    state["body"] = json.dumps(dict(incomplete_results=True, items=[repo(description={"bad": True})]))
    result = lookup()
    assert result["results"][0]["url"] == HOME + UPSTREAM
    assert result["source_reports"]["github:public"]["lookups"][0]["state"] == "incomplete"


@pytest.mark.parametrize("message", [b"", b"SSO authorization required", b"gh auth login"])
def test_a_code_alone_is_not_permission_to_send_a_query(offline, message):
    calls, state = offline
    state["err"] = message
    lookup()
    assert calls == ["gh", "ddgs"]


@pytest.mark.parametrize("var", ["GH_TOKEN", "GH_ENTERPRISE_TOKEN"])
def test_configured_identity_does_not_trigger_public_transport(offline, var):
    calls, _ = offline
    providers.os.environ[var] = "placeholder"
    lookup()
    assert "metadata" not in calls


def test_a_second_discover_action_is_not_the_initial_request(offline):
    calls, _ = offline
    plan = SimpleNamespace(task=SimpleNamespace(question=NAME, platform="github", rounds=[{}], target=""),
                           request=SimpleNamespace(legacy=False, budget=1, limit=3))
    step = SimpleNamespace(action="discover", query=NAME, sites=(), host="", read_limit=1)
    dr._discover(plan, step, fresh=True)
    assert calls == ["gh", "ddgs"]


def test_whole_name_with_spaces_keeps_the_matching_repository_in_a_single_read(offline, monkeypatch):
    calls, state = offline
    state.update(query="Sky Archive", items=[repo("other/sky-archive-cli"), repo("other/sky-archive-ui"), repo()])

    def read(url, **kw):
        calls.append(url)
        return Page(url=url, status=200, markdown="Sky Archive includes an open catalog of observations.")

    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research("Sky Archive", limit=3, platform="github", rounds=1, max_reads=1)
    assert calls == ["gh", "metadata", HOME + UPSTREAM]
    assert d["citations"][0]["discovery"]["repo_match"] == "name"


def test_keep_product_identity_ahead_of_a_wrapper_for_a_use_case(offline):
    _, state = offline
    state.update(query="SkyArchive Export", items=[repo("other/skyarchive-export"), repo("atlas/SkyArchive")])
    assert lookup(state["query"])["results"][0]["url"] == HOME + "atlas/SkyArchive"
