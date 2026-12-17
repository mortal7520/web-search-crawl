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
        links = [e for e in data["research"]["relations"] if e["kind"] == "links_to"]
        point = next(a for a in data["research"]["anchors"] if a["anchor_id"] == links[0]["anchor"])
        assert point["citation"] == links[0]["citations"][0]
        assert data["citations"][links[0]["citations"][1]-1]["url"] == BASE + ROOT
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

@pytest.mark.parametrize("topic", ["部署 步骤", "로컬 추론", "вывод"])
def test_project_identity_and_cross_language_use_stay_visible(gh, monkeypatch, topic):
    calls, replies = gh
    replies[:] = [[WRAPPER, "other/demo"], ["other/InkMills", ROOT, "fork/InkMill"]]
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="InkMill workspace."))
    data = dr.deep_research(f"InkMill {topic}", platform="github", limit=2, max_reads=2, rounds=1)
    assert len(calls) == 2 and calls[1][1] <= calls[0][1] <= 15
    assert calls[0][0][calls[0][0].index("--") + 1:] == ["InkMill", *topic.split()]
    assert calls[1][0][-4:] == ["--match", "name", "--", "InkMill"]
    assert [c["url"] for c in data["citations"]] == [BASE + ROOT, BASE + WRAPPER]
    assert data["citations"][0]["discovery"]["match_scope"] == "name"
    assert not data["evidence"]["direct"]
    assert "用途" in render_brief(data) and "README" not in render_brief(data)


@pytest.mark.parametrize("query", ["InkMill 版本 v2.1", "InkMill 3 测试", "InkMill Windows 安装", "InkMill 中文2"])
def test_name_leads_never_drop_version_or_platform_tokens(gh, query):
    calls, _ = gh
    providers.search_github(query, 4)
    assert all(c[c.index("--") + 1:] == query.split() for c, _ in calls)


@pytest.mark.parametrize("reply", [[], ["user/InkMill-helper"], ["fork/InkMill"], TimeoutError()])
def test_name_only_alternative_never_replaces_context_with_wrappers(gh, reply):
    calls, replies = gh
    replies[:] = [[WRAPPER], reply]
    result = providers.search_github("InkMill 离线运行", 3)
    assert [r["title"] for r in result] == [WRAPPER]
    assert len(calls) == 2


def test_do_not_expand_after_primary_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(providers, "find_bin", lambda *a: "gh.exe")
    def failed(command, **opts):
        calls.append(command)
        return 1, b"", b""
    monkeypatch.setattr(providers, "run_cmd", failed)
    assert providers.search_github("InkMill 离线运行", 5).state == "failed"
    assert len(calls) == 1

@pytest.mark.parametrize("second,status", [(["use/InkMill-extension"], "usable"),
                                          (["fork/InkMill"], "usable"), (TimeoutError(), "timeout")])
def test_empty_first_search_keeps_use_context_and_status(gh, second, status):
    calls, replies = gh
    replies[:] = [[], second]
    r = dr.federated_search("InkMill 本地推理", platform="github", limit=3, cache_ttl=0)
    report = r["source_reports"]["github"]
    assert calls[1][0][-5:] == ["--match", "name,description,readme", "--", "InkMill", "本地推理"]
    assert report["state"] == status
    assert [a["state"] for a in report["lookups"]] == ["empty", status]
    if status == "usable":
        assert r["results"][0]["title"] == second[0]


def test_optional_lookup_failure_is_visible_alongside_usable_results(gh):
    _, replies = gh
    replies[:] = [[WRAPPER], TimeoutError()]
    result = dr.federated_search("InkMill 本地推理", platform="github", limit=3, cache_ttl=0)
    report = result["source_reports"]["github"]
    assert result["results"][0]["title"] == WRAPPER and report["state"] == "usable"
    assert report["lookups"][-1] == {"scope": "name", "state": "timeout", "hits": 0}


def _plain_web(monkeypatch, urls):
    monkeypatch.setattr(dr, "search_ddgs", lambda q, limit: [
        dict(title="use case", url=u, source="ddgs") for u in urls])
    monkeypatch.setattr(dr, "rerank", lambda q, rows, top_k:
                        (sorted(rows, key=lambda r: r["url"] not in urls)[:top_k], "controlled"))


def test_public_research_keeps_use_case_and_cross_script_project(gh, monkeypatch):
    calls, replies = gh
    replies[:] = [["extra/InkMill-wrapper", ROOT, "fork/InkMill"]]
    urls = ["https://writing.example/guide", "https://writing.example/mirror"]
    _plain_web(monkeypatch, urls)
    original = dr.federated_search
    monkeypatch.setattr(dr, "federated_search", lambda q, **opts: original(
        q, **{**opts, "engines": ("ddgs", "firstparty")}))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown="InkMill 作品转换"))
    data = dr.deep_research("InkMill 作品转换", limit=2, rounds=1, max_reads=2)
    assert [r["input_url"] for r in data["fetched"]] == [urls[0], BASE + ROOT]
    assert len(calls) == 1 and calls[0][0][-2:] == ["--", "InkMill"]
    assert data["rounds"][0]["source_reports"]["firstparty:github"]["lookups"][0]["scope"] == "name"
    assert not data["evidence"]["direct"]
    assert data["citations"][1]["discovery"]["selection_reason"] == "project_name"


@pytest.mark.parametrize("query", ["InkMill 2024", "InkMill v3.0 说明", "InkMill Windows 说明",
                                    "InkMill site:example.org", '"InkMill" 说明', "普通 项目", "InkMill OtherTool"])
def test_web_never_issues_name_query_for_qualified_or_generic_request(gh, query):
    calls, _ = gh
    dr.federated_search(query, limit=3, engines=("ddgs", "firstparty"), _research_pool=True)
    assert calls == []


@pytest.mark.parametrize("extra,restore", [([], True), ([BASE+"else/InkMill"], False)])
def test_existing_unique_project_can_survive_the_display_cut(gh, monkeypatch, extra, restore):
    calls, _ = gh
    urls = ["https://writing.example/a", "https://writing.example/b", BASE + ROOT, *extra]
    _plain_web(monkeypatch, urls)
    r = dr.federated_search(QUERY, limit=2, engines=("ddgs", "firstparty"), _research_pool=True)
    assert calls == []
    assert [x["url"] for x in r["results"]] == [urls[0], urls[2] if restore else urls[1]]
    assert r["results"][1].get("selection_reason") == ("project_name" if restore else None)


def test_supplement_cannot_trigger_early_cutoff_or_change_first_rank(monkeypatch):
    import threading
    done, cancel = threading.Event(), threading.Event()
    lead = {"url": BASE + ROOT}
    def full():
        assert done.wait(2)
        return [{"url": "https://full.example/main"}]
    def early():
        done.set()
        return [{"url": f"https://index.example/{i}"} for i in range(4)]
    funcs = {"extra": lambda: [lead], "early": early, "full": full}
    groups, ranked, pending, _ = dr._collect(funcs, list(funcs), (), "", 2, cancel, auxiliary="extra")
    assert not pending and "full" in groups and groups["extra"] == [lead]
    assert all(x["url"] != lead["url"] for x in ranked)


@pytest.mark.parametrize("protect", [True, False])
def test_title_recovery_needs_provider_signal_and_preserves_first(monkeypatch, protect):
    q = "Life By the Sea"
    rows = [dict(url=f"https://reader.example/{n}", title="notes") for n in (1, 2)]
    hit = dict(url="https://museum.example/report", title=q+" - Research Unit")
    monkeypatch.setattr(dr, "search_ddgs", lambda *_: [hit, *rows] if protect else [*rows, hit])
    monkeypatch.setattr(dr, "rerank", lambda q, candidates, top_k: (rows, "controlled"))
    result = dr.federated_search(q, limit=2, engines=("ddgs",), _research_pool=True)
    assert result["results"][0] == rows[0]
    assert result["results"][1]["url"] == (hit if protect else rows[1])["url"]


def test_name_cannot_displace_the_matching_manual_or_paper_title():
    first = dict(url="https://inkmill.docs.example/guide", title="Tutorial")
    other = dict(url="https://notes.example", title="FAQ")
    project = dict(url=BASE + ROOT, title=ROOT)
    for match in [first, dict(other, title="InkMill: Paper Conversion")]:
        original = [match, other]
        assert dr.keep_identity(QUERY, "InkMill", [project], original, [], set()) == original


def test_unknown_assumptions_never_trigger_hidden_domain_or_version_queries(gh):
    calls, _ = gh
    for term in ["v3.0", "example.com", "v2", "X1", "Foo2", "v1.0-RC"]:
        dr.federated_search(term+" 说明", limit=3, engines=("ddgs", "firstparty"), _research_pool=True)
    assert not calls


def test_name_only_fallback_discloses_uncertainty(gh):
    _, replies = gh
    replies[:] = [[ROOT]]
    result = dr.federated_search("InkMill 本地部署", limit=3, engines=("ddgs", "firstparty"),
                                 _research_pool=True)
    one, = result["results"]
    assert one["selection_reason"] == "project_name"


def test_unique_project_aliases_share_a_slot_and_do_not_cost_an_exact_title():
    project = dict(url=BASE+ROOT)
    alt = dict(url=BASE+ROOT.lower()+"/")
    neighbor = dict(url="https://notes.example/work")
    rest = [neighbor, dict(neighbor, url="https://guide.example"), dict(neighbor, url="https://source.example")]
    assert dr.keep_identity(QUERY, "InkMill", [project], rest, [alt], set())[1]["url"] == project["url"]
    lead = [alt, neighbor]
    assert dr.keep_identity(QUERY, "InkMill", [project], lead, [], set()) == lead
    rest[-1].update(selection_reason="exact_title", title=QUERY)
    result = dr.keep_identity(QUERY, "InkMill", [project], rest, [], set())
    assert rest[-1] in result and len(result) == 3
