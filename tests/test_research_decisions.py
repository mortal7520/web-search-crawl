"""Read feedback is local, soft, and subordinate to actual user constraints."""
import importlib

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief

dr = importlib.import_module("wsc.search.deep_research")
A = "https://docs.example.net/first"
B = "https://docs.example.net/second"
C = "https://manual.example.org/same"


@pytest.fixture
def results(monkeypatch):
    state = dict(status=503, pages=[A, B, C], reports={}, calls=[], searches=[])

    def discover(q, **kw):
        state["searches"].append(q)
        return dict(ok=True, source_reports=state["reports"], results=[
            dict(url=u, title="Copper Print public manual", source="index") for u in state["pages"]
        ])

    def read(u, **kw):
        assert kw["respect_robots"]
        state["calls"].append(u)
        status = state["status"] if u == A else 200
        return Page(url=u, status=status, markdown="Copper Print explains proofs on press." if status == 200 else "",
                    meta={"final_url": u})

    monkeypatch.setattr(dr, "federated_search", discover)
    monkeypatch.setattr(dr, "fetch", read)
    return state


@pytest.mark.parametrize("status,expected", [(200, B), (404, B), (403, B), (429, C), (503, C)])
def test_failed_host_costs_a_slot_but_not_the_last_chance(results, status, expected):
    results["status"] = status
    d = dr.deep_research("Copper Print", max_reads=2, rounds=1)
    assert results["calls"] == [A, expected]
    reads = d["research"]["reads"]["attempts"]
    assert [r["remaining_total"] for r in reads] == [1, 0]
    if expected == C:
        assert reads[0]["state"] == "failed"
        assert reads[1]["reason"] == "read_feedback" and reads[1]["after_failure"] == 1
        assert d["research"]["frontier"]["pending"] == 1
        assert d["citations"][0]["url"] == C


def test_feedback_never_widens_user_scope_or_persists(results):
    for opts in [dict(sources=[A, B, C]), dict(target="Copper Print"), {}]:
        results["calls"].clear()
        if not opts:
            results["status"] = 200
        d = dr.deep_research("Copper Print", max_reads=2, rounds=1, **opts)
        assert [r["input_url"] for r in d["research"]["reads"]["attempts"]] == [A, B]
    results["status"] = 503
    d = dr.deep_research("site:docs.example.net Copper Print", max_reads=2, rounds=1)
    assert [r["input_url"] for r in d["research"]["reads"]["attempts"]] == [A, B]
    assert C not in [row["url"] for row in d["citations"]]


def test_retrieval_gap_shown_even_when_another_provider_found_something(results):
    results["reports"] = {"index": {"state": "usable"}, "second": {"state": "restricted"},
                          "third": {"state": "empty"}}
    d = dr.deep_research("Copper Print", max_reads=2, needs=["blueprint"], rounds=1)
    brief = render_brief(d)
    assert "访问受限（second）" in brief and "返回空列表（third）" in brief
    assert "有候选但未入选（index）" not in brief


def test_feedback_expires_after_other_reads_or_one_recovery():
    from wsc.search.frontier import LeadFrontier
    f = LeadFrontier()
    f.feedback(A, 1, 503, False)
    assert f.alternate(B, [B, C], {B: {"topic"}}) is None
    assert f.alternate(B, [B, C], {}) == (C, 1)
    f.feedback(C, 2, 200, True)
    assert f.alternate(B, [B, C], {}) == (C, 1)
    f.feedback(C, 3, 200, True)
    assert f.alternate(B, [B, C], {}) is None
    f.feedback(A, 4, 429, False)
    f.feedback(B, 5, 200, True)
    assert f.alternate(B, [B, C], {}) is None


PRODUCT = "SalixFlow document routing"
REPO = "https://github.com/example/SalixFlow"


@pytest.fixture
def noisy(monkeypatch):
    state = dict(reads=[], searches=[], reports={}, weak="Orchard blooms and fruit.",
                 body="SalixFlow document routing. Read the installation manual.", final=REPO, alt=REPO,
                 preview="Orchard fruit", fork=False)

    def discover(q, **kw):
        state["searches"].append((kw["platform"], q))
        if kw["platform"] == "github":
            return dict(ok=True, results=[dict(url=state["alt"], title="example/SalixFlow",
                                               is_fork=state["fork"], source="gh_cli", repo_match="name")])
        return dict(ok=True, source_reports=state["reports"], results=[
            dict(url=u, title=state["preview"], snippet="Apples in season.", source="fruit") for u in [A, B, C]])

    def read(u, **kw):
        assert kw["respect_robots"]
        state["reads"].append(u)
        if u == REPO:
            assert kw["engine"] == "http" and kw["exact_url"]
            return Page(url=u, status=200, markdown=state["body"], meta={"final_url": state["final"]})
        return Page(url=u, status=200, markdown=state["weak"], meta={"final_url": u})

    monkeypatch.setattr(dr, "federated_search", discover)
    monkeypatch.setattr(dr, "fetch", read)
    return state


def test_route_changes_only_after_first_body_confirms_all_previews_missed(noisy):
    d = dr.deep_research(PRODUCT, max_reads=2)
    assert noisy["searches"] == [("web", PRODUCT), ("github", PRODUCT)]
    assert noisy["reads"] == [A, REPO]
    assert [c["url"] for c in d["citations"]] == [REPO]
    assert [r["state"] for r in d["research"]["reads"]["attempts"]] == ["unmatched", "cited"]
    assert d["rounds"][1]["action"] == "project_index"
    assert d["evidence"]["unread"] == [B, C]


@pytest.mark.parametrize("why", ["body", "hit", "one_read", "one_round", "attempted", "directive", "version",
                                 "target", "site", "two_names", "anonymous"])
def test_no_new_channel_if_relevant_constrained_attempted_or_out_of_budget(noisy, why):
    q, opts = PRODUCT, dict(max_reads=2)
    if why == "body":
        noisy["weak"] = noisy["body"]
    elif why == "hit":
        noisy["preview"] = "SalixFlow"
    elif why == "one_read":
        opts.update(max_reads=1)
    elif why == "one_round":
        opts.update(rounds=1)
    elif why == "attempted":
        noisy["reports"] = {"firstparty:github": {"state": "restricted"}}
    elif why == "target":
        opts.update(target="SalixFlow")
    else:
        q = {"site": "site:docs.example.net " + q, "directive": q + " -fruit", "version": q + " v2",
             "two_names": q + " OtherFlow", "anonymous": "document routing"}[why]
    d = dr.deep_research(q, **opts)
    assert all(p == "web" for p, _ in noisy["searches"])
    assert len(noisy["reads"]) <= opts["max_reads"] and REPO not in noisy["reads"]
    if why == "body":
        assert d["citations"][0]["url"] == A and len(noisy["reads"]) == 2


@pytest.mark.parametrize("why", ["offsite", "fork", "redirect", "other_project", "near_name"])
def test_specialist_name_is_not_a_waiver_for_weak_or_external_destinations(noisy, why):
    if why in {"redirect", "other_project"}:
        noisy["final"] = "https://mirror.example.com/SalixFlow" if why == "redirect" else REPO + "-mirror"
    elif why == "fork":
        noisy["fork"] = True
    else:
        noisy["alt"] = (REPO.replace(".com", ".com.org") if why == "offsite" else REPO + "-guide")
    d = dr.deep_research(PRODUCT, max_reads=2)
    assert noisy["searches"] == [("web", PRODUCT), ("github", PRODUCT)]
    assert len(noisy["reads"]) <= 2 and (why in {"redirect", "other_project"}) == (REPO in noisy["reads"])
    assert all(u in {A, B, C, REPO} for u in noisy["reads"])
    assert not any("SalixFlow" in c["url"] for c in d["citations"])


@pytest.mark.parametrize("ceiling", [0, 1, 2])
def test_specialist_has_no_extra_read_and_requires_a_native_name_check(monkeypatch, ceiling):
    calls, repos = [], []
    pool = [dict(url=u, title="Orchard fruit", snippet="Apples in season.", source="web") for u in [A, B, C]]
    search = dr.federated_search

    def web(q, **kw):
        if kw["platform"] == "github":
            return search(q, **kw)
        return dict(ok=True, source_reports={"web": {"state": "usable"}}, results=pool)

    def provider(platform, q, limit):
        repos.append(q)
        return []

    def read(url, **kw):
        calls.append(url)
        return Page(url=url, status=429, meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", web)
    monkeypatch.setattr(dr, "search_platform_cli", provider)
    monkeypatch.setattr(dr, "search_ddgs", lambda *a, **kw: [
        dict(url=REPO, title="SalixFlow", source="ddgs", snippet="unverified ownership")])
    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research(PRODUCT, max_reads=ceiling, rounds=2)
    assert len(calls) <= ceiling
    assert len(repos) == int(ceiling == 2)
    assert REPO not in calls
    assert not d["citations"]
