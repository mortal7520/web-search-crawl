"""The same research cycle must govern CLI, MCP and library calls."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.observation import Observation
from wsc.search.planning import Decision, ResearchPlan, ResearchRequest
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
URLS = [f"https://sample.example/{i}" for i in range(7)]


def test_plan_replay_has_no_side_effects():
    o = Observation("sample")
    plan = ResearchPlan(ResearchRequest("sample", "web", "", (), 7, 3, 4, 5), o)
    initial = plan.decide()
    assert initial.action == "discover" and initial.read_limit == 4
    logs = [dict(action="discover", query="sample", ok=True, fetched=4)]
    hits = [dict(url=URLS[4])]
    o.offer(hits[0], "sample", 5, 1)
    o.finish_round(logs[0], hits, [])
    choice = plan.decide()
    assert choice == plan.decide()
    assert choice.action == "remaining" and choice.read_limit == 2
    assert not o.seen and o.remaining() == URLS[4:5]
    o.plan(URLS[4:5], 1)
    assert plan.decide().stop == "no_new_candidates"


@pytest.fixture
def routes(monkeypatch):
    queries, reads = [], []

    def search(q, **opts):
        queries.append(q)
        return {"ok": True, "results": [dict(url=u) for u in URLS]}

    def fetch(url, **opts):
        assert opts["respect_robots"] and url in URLS
        reads.append(url)
        if url in URLS[:4]:
            return Page(url=url, status=403, error="denied", title="pollution")
        return Page(url=url, status=200, markdown="Readable sample evidence.", meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    return queries, reads


@pytest.mark.parametrize("surface", ["library", "cli", "mcp"])
def test_trace_and_limits_across_surfaces(routes, surface, capsys):
    queries, reads = routes
    if surface == "cli":
        assert main(["research", "sample", "--limit", "7", "--rounds", "3"]) == 0
        data = json.loads(capsys.readouterr().out)
    elif surface == "mcp":
        data = json.loads(research("sample", limit=7, rounds=3))
    else:
        data = dr.deep_research("sample", limit=7, rounds=3)
    assert queries == ["sample"] and sorted(reads) == URLS
    assert [(r["action"], r["read_limit"], r["fetched"]) for r in data["rounds"]] == [
        ("discover", 4, 4), ("remaining", 2, 2), ("remaining", 2, 1)]
    assert len(data["failed_fetches"]) == 4
    assert [c["url"] for c in data["citations"]] == URLS[4:]
    assert data["evidence"]["halt"] == "round_limit"


def test_closed_scope_and_zero_budget(routes):
    queries, reads = routes
    d = dr.deep_research("sample", sources=URLS[4:], rounds=3, max_fetch=1)
    assert not queries and reads == [URLS[4]]
    assert d["rounds"][0]["action"] == "supplied" and d["evidence"]["halt"] == "closed_pool"
    empty = dr.deep_research("sample", max_fetch=0, rounds=3)
    assert empty["evidence"]["halt"] == "no_read_budget" and reads == [URLS[4]]
    assert empty["rounds"][0]["read_limit"] == 0
    assert "evidence" not in dr.deep_research("sample", schema_version=1)


def test_unknown_decision_cannot_open_a_route(routes):
    plan = ResearchPlan(ResearchRequest("sample", "web", "", (), 1, 1, 1, 5), Observation("sample"))
    with pytest.raises(ValueError):
        dr._discover(plan, Decision("unknown", "not sent", 1, ()), fresh=False)
    assert routes == ([], [])


@pytest.mark.parametrize("winner", [False, True])
def test_noisy_first_batch_does_not_steer_search(monkeypatch, routes, winner):
    from wsc.search.brief import render_brief

    queries, _ = routes

    def fetch(url, **opts):
        body = "A guide to unrelated travel and tourism."
        if winner and url == URLS[-1]:
            body = "Cedar valley expedition detailed measurements."
        return Page(url=url, status=200, title="An unrelated guide", markdown=body)

    monkeypatch.setattr(dr, "fetch", fetch)
    q = "Cedar valley expedition"
    d = dr.deep_research(q, rounds=3, limit=7)
    assert queries == [q]
    assert [r["progress"] for r in d["rounds"][:2]] == ["unresolved"] * 2
    assert [r["unread"] for r in d["rounds"]] == [3, 1, 0]
    e = d["evidence"]
    assert e["assessment"]["status"] == ("passages" if winner else "unresolved")
    assert ("no_matching_passage" in e["gaps"]) != winner
    if winner:
        assert e["passages"][0]["url"] == URLS[-1]
    else:
        assert "尚未核到所求内容" in render_brief(d)


def test_read_failure_and_search_success_are_distinct(routes):
    d = dr.deep_research("sample", rounds=1)
    assert d["ok"] and d["rounds"][0]["failed"] == len(d["failed_fetches"]) == 4
    assert d["rounds"][0]["cited"] == 0 and d["evidence"]["assessment"]["status"] == "unresolved"
    assert "read_failures" in d["evidence"]["gaps"]


def test_partial_closed_scope_never_becomes_complete(routes):
    d = dr.deep_research("sample", sources=URLS[4:], max_fetch=1)
    state = d["evidence"]["assessment"]
    assert state["platform"] == "supplied" and state["source_count"] == 3
    assert state["status"] == "passages" and "source_pool_partial" in d["evidence"]["gaps"]


@pytest.mark.parametrize("cap", [0, 1, 2])
def test_same_closed_request_on_all_entrances(routes, capsys, cap):
    queries, reads = routes
    urls = URLS[4:6]
    options = dict(sources=urls, max_fetch=cap)
    library = dr.deep_research("sample", **options)
    mcp = json.loads(research("sample", **options))
    code = main(["research", "sample", "--max-fetch", str(cap), "--source", urls[0], "--source", urls[1]])
    cli = json.loads(capsys.readouterr().out)
    assert code == (0 if cap else 1)
    assert not queries and sorted(reads) == sorted(urls[:cap] * 3)
    assessment = library["evidence"]["assessment"]
    assert assessment["required"] == "supplied_sources" and assessment["reads"] == cap
    for result in (library, cli, mcp):
        assert result["evidence"]["assessment"] == assessment
        assert result["evidence"]["unread"] == urls[cap:]
        assert result["rounds"][0]["read_limit"] == cap
        assert [row["url"] for row in result["citations"]] == urls[:cap]


DOCUMENT = "https://survey.example/reports/ICE-LOG/"
NOTE = "https://survey.example/news"
QUESTION = "site:survey.example ICE-LOG albedo salinity"


@pytest.mark.parametrize("case", ["ok", "denied", "wrong_title", "redirect", "links", "split"])
def test_criteria_use_one_verified_landing(monkeypatch, case):
    from wsc.search.brief import render_brief

    asked = []
    other = "https://survey.example/older/ICE-LOG/"
    text = "x" * 6100 + "\nAn albedo measurement.\nReported salinity in summer."

    def search(q, **kw):
        asked.append(q)
        urls = [NOTE] if len(asked) == 1 else [DOCUMENT, other] if case == "split" else [DOCUMENT]
        return dict(ok=True, results=[dict(url=u, title="ICE-LOG", snippet="albedo salinity") for u in urls])

    def read(u, **kw):
        assert kw["respect_robots"]
        if u == NOTE:
            return Page(url=u, status=200, title="ICE-LOG", markdown="The summary mentions albedo and salinity.")
        if case == "denied":
            return Page(url=u, status=403, error="denied", markdown=text)
        final = NOTE if case == "redirect" else u
        body = text
        if case == "links":
            body = "See [albedo report](https://survey.example/salinity)."
        if case == "split":
            body = "An albedo measurement." if u == DOCUMENT else "Reported salinity in summer."
        return Page(url=u, status=200, title="ICE-LOG-v2" if case == "wrong_title" else "ICE-LOG: Data",
                    markdown=body, meta={"final_url": final})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research(QUESTION)
    e = d["evidence"]
    assert asked == [QUESTION, "site:survey.example ICE-LOG"]
    assert "document_label" in d["rounds"][0]["pending_checks"]
    assert "title_unconfirmed" not in e["gaps"]
    if case == "ok":
        assert e["halt"] == "document_terms_located"
        assert not d["rounds"][-1]["pending_checks"]
        for check in e["assessment"]["checks"][1:]:
            point, = check["points"]
            assert point["url"] == DOCUMENT and point["start"] > 6000
            assert point["excerpt"] == text[point["start"]:point["end"]]
        assert "同一页" in render_brief(d)
    else:
        assert e["assessment"]["status"] in {"candidate", "unresolved"}
        assert d["rounds"][-1]["pending_checks"] and "尚未" in render_brief(d)
        assert "document_terms_located" != e["halt"]


def test_sufficient_observation_stops_without_spending_second_round(monkeypatch):
    queries = []
    def search(q, **kw):
        queries.append(q)
        return dict(ok=True, results=[dict(url=NOTE), dict(url=DOCUMENT)])
    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, title="ICE-LOG",
                                                         markdown="The albedo and salinity results."))
    d = dr.deep_research(QUESTION, rounds=3, max_fetch=1)
    assert queries == [QUESTION] and d["citations"][0]["url"] == DOCUMENT
    assert d["evidence"]["halt"] == "document_terms_located"
    assert d["evidence"]["unread"] == [NOTE]


@pytest.mark.parametrize("cap", [1, 2])
def test_document_checks_do_not_reorder_or_expand_a_closed_pool(monkeypatch, cap):
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("closed pool"))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, title="ICE-LOG",
                        markdown="The albedo and salinity results.", meta={"final_url": u}))
    d = dr.deep_research(QUESTION, sources=[NOTE, DOCUMENT], max_fetch=cap)
    e = d["evidence"]
    assert e["halt"] == "closed_pool" and [p["url"] for p in d["fetched"]] == [NOTE, DOCUMENT][:cap]
    assert e["assessment"]["status"] == ("unresolved" if cap == 1 else "document_terms_located")
    assert [c["state"] for c in e["assessment"]["checks"] if c["kind"] == "source"] == [
        "observed", "missing" if cap == 1 else "observed"]


@pytest.mark.parametrize("hint", ["heading", "latest-version", "successor-version"])
def test_competing_edition_prevents_early_stop(monkeypatch, hint):
    from wsc.search.brief import render_brief
    older = "https://survey.example/drafts/ICE-LOG/"
    queries, reads = [], []
    def search(q, **kw):
        queries.append(q)
        return dict(ok=True, results=[dict(url=older if q == QUESTION else DOCUMENT)])
    def read(u, **kw):
        assert u in {older, DOCUMENT} and kw["respect_robots"]
        reads.append(u)
        html, heading = "", "ICE-LOG: Data"
        if u == older:
            if hint == "heading":
                heading = "Notes on ICE-LOG"
            else:
                html = f'<head><link rel="{hint}" href="{DOCUMENT}"></head>'
        return Page(url=u, status=200, html=html, title="ICE-LOG: Data",
                    markdown=f"# {heading}\n\nMeasurements of albedo and salinity.", meta={"final_url": u})
    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research(QUESTION, rounds=3)
    assert queries == [QUESTION, "site:survey.example ICE-LOG"] and reads == [older, DOCUMENT]
    assert "document_label" in result["rounds"][0]["pending_checks"]
    assert result["evidence"]["halt"] == "document_terms_located"
    label, *terms = result["evidence"]["assessment"]["checks"]
    assert label["urls"] == [DOCUMENT] and label["conflicts"][0]["url"] == older
    assert all(t["urls"] == [DOCUMENT] for t in terms)
    assert ("主标题" if hint == "heading" else "版本") in render_brief(result)
    if hint != "heading":
        trace, = result["evidence"]["source_traces"]
        assert trace["kind"] == hint and trace["state"] == "matched_url"


def test_version_claim_alone_never_grants_read_or_supplies_query(monkeypatch):
    from wsc.search.brief import render_brief
    hidden = "https://survey.example/secret/ICE-LOG/"
    queries, reads = [], []
    def search(q, **kw):
        queries.append(q)
        return dict(ok=True, results=[dict(url=DOCUMENT)])
    def read(u, **kw):
        reads.append(u)
        return Page(url=u, status=200, title="ICE-LOG", meta={"final_url": u},
                    markdown="Measurements of albedo and salinity.",
                    html=f'<head><link rel="latest-version" href="{hidden}"></head>')
    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research(QUESTION, rounds=3)
    assert queries == [QUESTION, "site:survey.example ICE-LOG", 'site:survey.example "ICE-LOG"']
    assert reads == [DOCUMENT] and hidden not in json.dumps(d)
    assert d["evidence"]["assessment"]["status"] == "candidate"
    assert "document_identity_uncertain" in d["evidence"]["gaps"]
    assert "原件尚未核实" in render_brief(d)


def test_main_heading_ignores_examples_and_preserves_offsets():
    from wsc.search.sections import main_heading
    body = "> # quoted\r\n\r\n"+chr(96)*3+"\r\n# fenced\r\n"+chr(96)*3+"\r\n\r\nICE-LOG\r\n=======\r\n"
    hit = main_heading(body)
    assert hit["title"] == "ICE-LOG"
    assert body[hit["start"]:hit["end"]] == "ICE-LOG\r\n=======\r\n"


@pytest.mark.parametrize("opts", [{}, {"sources": URLS[4:]}, {"max_fetch": 0}])
def test_stopped_run_needs_no_more_network(routes, opts, monkeypatch):
    """Once planning stops, delivery can use only the receipts already collected."""
    deliver = dr._deliver
    seen = []

    def finish(run, halt, binding, previous):
        def forbidden(*args, **kwargs):
            pytest.fail("delivery attempted another search or read")

        monkeypatch.setattr(dr, "fetch", forbidden)
        monkeypatch.setattr(dr, "federated_search", forbidden)
        assert run.plan.decide().stop == halt
        observed = run.plan.task
        assert sum(row["fetched"] for row in observed.rounds) == len(observed.readings)
        seen.append(halt)
        return deliver(run, halt, binding, previous)

    monkeypatch.setattr(dr, "_deliver", finish)
    result = dr.deep_research("sample", rounds=3, limit=7, **opts)
    assert seen == [result["evidence"]["halt"]]
    assert result["evidence"]["assessment"]["reads"] == len(routes[1])


@pytest.mark.parametrize("surface", ["library", "cli", "mcp"])
def test_one_budget_for_all_rounds_and_user_scope(monkeypatch, capsys, surface):
    q = "只在 lab.example 查 quartz calibration，最多读 2 页"
    urls = ["https://lab.example.bad.test/sample", "https://a.lab.example/sample",
            "https://lab.example/one", "https://lab.example/two"]
    reads = []

    def search(query, **kwargs):
        assert query == "site:lab.example quartz calibration"
        return dict(ok=True, results=[dict(url=url) for url in urls])

    def fetch(url, **kwargs):
        assert kwargs["respect_robots"] and kwargs["exact_url"]
        reads.append(url)
        return Page(url=url, status=403 if url == urls[1] else 200,
                    markdown="A report about quartz calibration.", meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    if surface == "cli":
        assert main(["research", q, "--rounds", "3", "--max-fetch", "1"]) == 0
        data = json.loads(capsys.readouterr().out)
    elif surface == "mcp":
        data = json.loads(research(q, rounds=3, max_fetch=1))
    else:
        data = dr.deep_research(q, rounds=3, max_fetch=1)
    assert data["query"] == q and reads == urls[1:3]
    assert [r["fetched"] for r in data["rounds"]] == [1, 1]
    assert urls[0] not in json.dumps(data)
    assert data["evidence"]["halt"] == "total_read_limit"
    assert data["evidence"]["assessment"]["total_read_limit"] == 2
    assert data["evidence"]["unread"] == urls[3:]


def test_user_limits_cannot_be_relaxed_by_supplied_sources(routes):
    q = "只在 sample.example 查询 sample，最多读 1 页"
    assert dr.deep_research(q, sources=["https://other.example/"])["error"] == "invalid_source"
    assert routes == ([], [])
    data = dr.deep_research(q, sources=URLS[4:])
    assert routes == ([], [URLS[4]])
    assert data["evidence"]["unread"] == URLS[5:]
    assert dr.deep_research("sample，最多读 0 页", sources=URLS)["fetched"] == []
    assert routes == ([], [URLS[4]])


def test_limits_reserve_full_paper_cost_before_lookup(monkeypatch):
    monkeypatch.setattr(dr, "lookup_title", lambda *a: pytest.fail("unexpected lookup"))
    monkeypatch.setattr(dr, "_prepare", lambda *a: pytest.fail("unexpected read"))
    result = dr.deep_research("arXiv:2306.12345v3，最多读 1 页", find="Recall", paper_reader=object())
    assert result["error"] == "insufficient_read_budget"


def test_limited_host_uses_existing_idna_and_rejects_redirect(monkeypatch):
    url = "https://xn--fsqu00a.xn--fiqs8s/item"
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=[dict(url=url)]))

    def redirected(u, **kwargs):
        assert u == url and kwargs["exact_url"]
        return Page(url=u, status=200, markdown="A report about quartz calibration.",
                    meta={"final_url": "https://other.example/sample"})

    monkeypatch.setattr(dr, "fetch", redirected)
    d = dr.deep_research("只在例子.中国搜索 quartz calibration，最多读 1 页")
    assert not d["citations"] and d["failed_fetches"][0]["error"] == "unverified_final_url"


@pytest.mark.parametrize("full", [False, True])
def test_required_text_needs_one_original_and_guides_next_round(monkeypatch, full):
    from wsc.search.brief import render_brief

    q = "只在 sample.example 查 calibration，正文必须包含“Alpha”和“Beta”，最多读 3 页"
    fetched, queries = [], []

    def search(query, **kwargs):
        queries.append(query)
        return dict(ok=True, results=[dict(url=u, title="Alpha Beta", snippet="Alpha Beta") for u in URLS[:3]])

    def read(url, **kwargs):
        fetched.append(url)
        body = ["Alpha calibration [link](https://sample.example/Beta)",
                "Beta calibration expression with alpha only.",
                "Calibration: Alpha then Beta." if full else "Calibration still missing."][URLS.index(url)]
        return Page(url=url, status=200, markdown=body, meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    result = dr.deep_research(q, rounds=3, max_fetch=1)
    assert queries == ["site:sample.example calibration"] and fetched == URLS[:3]
    assert result["rounds"][0]["pending_checks"] == ["Beta"]
    assert result["rounds"][1]["pending_checks"] == ["common_source"]
    evidence = result["evidence"]
    assessment = evidence["assessment"]
    assert assessment["required"] == "body_text"
    assert assessment["supported_by"] == ([URLS[2]] if full else [])
    assert assessment["status"] == ("text_located" if full else "candidate")
    assert evidence["halt"] == ("text_located" if full else "total_read_limit")
    assert ("document_terms_missing" in evidence["gaps"]) != full
    literals = [row for row in assessment["checks"] if row["kind"] == "literal"]
    assert [row["urls"] for row in literals] == ([[URLS[2]]] * 2 if full else [[URLS[0]], [URLS[1]]])
    assert ("分散在不同来源" in render_brief(result)) != full


def test_partial_witnesses_retain_original_positions_and_one_real_gap(monkeypatch):
    from wsc.search.brief import render_brief

    bodies = dict(zip(URLS[:3], ["phase only", "shift only", "phase and amplitude"], strict=True))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=bodies[u],
                                                        meta={"final_url": u}))
    result = dr.deep_research("probe，正文必须包含“phase”、“shift”、“amplitude”和“drift”",
                              sources=URLS[:3], max_fetch=3)
    assessment = result["evidence"]["assessment"]
    assert not assessment["supported_by"]
    assert result["rounds"][0]["pending_checks"] == ["drift"]
    assert "4 项文字条件中已定位 3 项" in render_brief(result)
    points = [p for row in assessment["checks"] for p in row.get("points", ())]
    assert [p["url"] for p in points] == [URLS[2], URLS[1], URLS[2]]
    for p in points:
        assert bodies[p["url"]][p["start"]:p["end"]] == p["excerpt"]


@pytest.mark.parametrize("budget", ["零", "一", "两"])
def test_natural_scope_controls_real_research_loop(monkeypatch, budget):
    q = f"最多看{budget}页，calibration，只看 sample.example，同一页要有“quartz”和“shift”"
    read = []

    def search(query, **kwargs):
        assert query == "site:sample.example calibration" + (' "quartz" "shift"' if read else "")
        return {"ok": True, "results": [{"url": u} for u in ["https://sample.example.invalid/x", *URLS[:3]]]}

    def fetch(u, **kwargs):
        assert kwargs["respect_robots"] and kwargs["exact_url"]
        read.append(u)
        return Page(url=u, status=200, markdown="quartz shift" if u == URLS[1] else "quartz",
                    meta={"final_url": u})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    result = dr.deep_research(q, rounds=3, max_fetch=1)
    assessment = result["evidence"]["assessment"]
    assert result["query"] == q
    assert assessment["sites"] == ["sample.example"]
    assert assessment["total_read_limit"] == "零一两".index(budget)
    assert read == URLS[:assessment["total_read_limit"]]
    assert assessment["supported_by"] == (URLS[1:2] if budget == "两" else [])


def test_exact_text_can_stop_or_trigger_scoped_search(monkeypatch):
    q = "只在 sample.example 搜 calibration，正文必须包含“phase shift”"
    queries = []

    def search(query, **kwargs):
        queries.append(query)
        return dict(ok=True, results=[dict(url=URLS[len(queries)-1])])

    def read(url, **kwargs):
        return Page(url=url, status=200, meta={"final_url": url},
                    markdown="Calibration phase shift" if url == URLS[1] else "Calibration reference only.")

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    data = dr.deep_research(q, rounds=3, max_fetch=1)
    assert queries == ["site:sample.example calibration", 'site:sample.example calibration "phase shift"']
    assert data["evidence"]["assessment"]["supported_by"] == [URLS[1]]
    assert data["evidence"]["halt"] == "text_located"


def test_joint_context_takes_priority_over_first_occurrence(monkeypatch):
    body = ("Record.stat(mode=True)\n"
            "Other(mode, flag)\n"
            "Record.walk [link](https://test.example/mode/flag)\n"
            "Record.walk(mode=False, flag=None)\n")
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=body, meta={"final_url": u}))
    q = "package.Record.walk，正文必须包含“mode”和“flag”"
    data = dr.deep_research(q, sources=URLS[:1])
    checks = [c for c in data["evidence"]["assessment"]["checks"] if c["kind"] == "literal"]
    assert len(checks) == 2
    for c in checks:
        point, = c["points"]
        assert body[point["start"]:point["end"]] == point["excerpt"] == "Record.walk(mode=False, flag=None)"
    assert "mode、flag  字符" in research(q, sources=URLS[:1], brief=True)


@pytest.mark.parametrize("first", [
    "tools.Record.walk(path)\nOther(mode,flag)",
    "Record.walk(mode,flag)[¶](#other.Record.walk)",
    "tools.Record.walk(path) and Other(mode,flag)",
    "tools.Record.walk(mode,flag)[¶](#other.Record.walk)",
    "tools.Record.walk(path)[¶](#tools.Record.walk)\nSee mode and flag.",
])
def test_wrong_object_does_not_end_research(monkeypatch, first):
    q = "tools.Record.walk，正文必须包含“mode”和“flag”"
    bodies = [first, "Other(mode,flag)", "Record.walk(mode,flag)[¶](#tools.Record.walk)"]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=[dict(url=u) for u in URLS[:3]]))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=bodies[URLS.index(u)],
                                                          meta={"final_url": u}))
    miss = dr.deep_research(q, max_fetch=1, rounds=1)
    assert miss["evidence"]["assessment"]["status"] == "candidate"
    assert not miss["evidence"]["assessment"]["supported_by"]
    assert "signature_missing" in miss["evidence"]["gaps"]
    assert not miss["ok"] and miss["error"] == "signature_missing"
    found = dr.deep_research(q, max_fetch=1, rounds=3)
    assert found["evidence"]["assessment"]["supported_by"] == [URLS[2]]
    assert found["evidence"]["halt"] == "text_located"
    assert len(found["rounds"]) == 3 and not found["rounds"][-1]["pending_checks"]


@pytest.mark.parametrize("surface", ["library", "cli", "mcp"])
def test_target_and_text_require_same_landing(monkeypatch, capsys, surface):
    q = "calibration，正文必须包含“quartz”"
    target = "Field Manual"
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=[dict(url=u) for u in URLS[:3]]))

    def fetch(url, **kw):
        return Page(url=url, status=200, title="Appendix" if url == URLS[1] else target,
                    markdown="calibration without reference" if url == URLS[0] else "quartz calibration",
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", fetch)
    split = dr.deep_research(q, target=target, rounds=2, max_fetch=1)
    assert not split["evidence"]["assessment"]["supported_by"]
    assert "target_terms_missing" in split["evidence"]["gaps"]
    assert not split["ok"] and not split["evidence"]["direct"]
    if surface == "cli":
        assert main(["research", q, "--rounds", "3", "--max-fetch", "1", "--target", target]) == 0
        result = json.loads(capsys.readouterr().out)
    elif surface == "mcp":
        result = json.loads(research(q, target=target, rounds=3, max_fetch=1))
    else:
        result = dr.deep_research(q, target=target, rounds=3, max_fetch=1)
    assert result["evidence"]["assessment"]["supported_by"] == [URLS[2]]
    assert "identity_unverified" in result["evidence"]["gaps"]
    assert [item["url"] for item in result["evidence"]["direct"]] == [URLS[2]]


def test_title_probe_keeps_site_and_all_text_requirements(monkeypatch):
    target = "Archive Index"
    name = 'site:sample.example "Archive Index"'
    calls = []

    def search(query, **kw):
        calls.append(query)
        return dict(ok=True, results=[dict(url=URLS[0], title=target)] if query == name else [])

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, title=target,
                                                        markdown="Original printed guide", meta={"final_url": u}))
    q = "只在 sample.example 查 printed，正文必须包含“printed”和“guide”"
    result = dr.deep_research(q, target=target, rounds=2)
    assert calls == ["Archive Index site:sample.example printed", name]
    assert result["evidence"]["assessment"]["supported_by"] == URLS[:1]
    assert not dr.deep_research(q.replace("guide", "newspaper"), target=target)["ok"]
    calls.clear()
    dr.deep_research(q.replace("printed，", "printed -draft，"), target=target)
    assert all("-draft" in query for query in calls)


def test_incompatible_checks_cannot_grant_a_stop_or_a_supporting_reference(monkeypatch):
    task = Observation("field guide")
    task.originals = {url: {"url": url} for url in URLS[:2]}
    task.rounds = [dict(query="field guide", fetched=2, hits=2, ok=True)]
    req = ResearchRequest("field guide", "web", "", (), 3, 1, 2, 10,
                          terms=("Alpha", "Beta"), required_text=("Alpha", "Beta"))
    plan = ResearchPlan(req, task)
    checks = [dict(kind="literal", state="observed", urls=[url], term=term)
              for term, url in zip(req.terms, URLS[:2], strict=True)]
    monkeypatch.setattr(ResearchPlan, "_checks", lambda self: checks)
    plan.checkpoint()
    assert task.rounds[-1]["pending_checks"] == ["common_source"]
    assert plan.decide().stop == "round_limit"
    assert not plan.assess({"gaps": []})["supported_by"]
    checks[1]["urls"] = checks[0]["urls"]
    plan.checkpoint()
    assert plan.decide().stop == "text_located"
    assert task.rounds[-1]["supported_by"] == plan.assess({"gaps": []})["supported_by"] == [URLS[0]]


def test_query_hints_are_not_certified_by_literal_checks(routes):
    from wsc.search.brief import render_brief
    q = "只在 sample.example 查 sample 1990 年之前的初版，正文必须包含“evidence”，最多读 1 页"
    data = dr.deep_research(q, sources=URLS[4:6])
    assessment = data["evidence"]["assessment"]
    assert assessment["query_context"] == "sample 1990 年之前的初版"
    assert assessment["supported_by"] == [URLS[4]]
    assert "检索提示（未逐项核实）  sample 1990 年之前的初版" in render_brief(data)
    assert data["rounds"][0]["pending_checks"] and data["evidence"]["halt"] == "closed_pool"


@pytest.mark.parametrize("surface", ["library", "cli", "mcp"])
@pytest.mark.parametrize("case", ["first", "late", "denied", "different_pages"])
def test_read_budget_follows_current_evidence(monkeypatch, capsys, surface, case):
    from wsc.search.brief import render_brief

    q = "只在 sample.example 查 calibration，正文必须包含“quartz”和“drift”"
    calls = []
    hits = [dict(url=u, title="calibration", snippet="quartz drift" if i in (0, 4) else "quartz")
            for i, u in enumerate(URLS[:5])]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=hits))

    def fetch(u, **kw):
        assert kw["respect_robots"] and kw["exact_url"]
        calls.append(u)
        full = (case == "first" and u == URLS[0]) or (case == "late" and u == URLS[4])
        body = "calibration quartz drift" if full else "calibration quartz only"
        if case == "different_pages" and u == URLS[4]:
            body = "calibration drift only"
        return Page(url=u, status=403 if case == "denied" and u == URLS[4] else 200,
                    markdown=body, meta={"final_url": u})

    monkeypatch.setattr(dr, "fetch", fetch)
    cap = 4 if case == "first" else 2
    if surface == "cli":
        assert main(["research", q, "--rounds", "1", "--max-fetch", str(cap)]) == 0
        result = json.loads(capsys.readouterr().out)
    elif surface == "mcp":
        result = json.loads(research(q, rounds=1, max_fetch=cap))
    else:
        result = dr.deep_research(q, rounds=1, max_fetch=cap)
    assert calls == ([URLS[0]] if case == "first" else [URLS[0], URLS[4]])
    expected = {"first": [URLS[0]], "late": [URLS[4]]}.get(case, [])
    assert result["evidence"]["assessment"]["supported_by"] == expected
    assert result["rounds"][0]["fetched"] == len(calls)
    assert result["rounds"][0]["unread"] == 5 - len(calls)
    if case == "different_pages":
        assert result["rounds"][0]["pending_checks"] == ["common_source"]
        assert "分散在不同来源" in render_brief(result)
        assert "[2] drift" in render_brief(result)
    if case == "late":
        route = result["citations"][1]["discovery"]
        assert route["rank"] == 5 and route["sought"] == ["drift"]
    if case == "denied":
        assert "2 项文字条件中已定位 1 项" in render_brief(result)
        assert len(result["failed_fetches"]) == 1
        assert result["rounds"][0]["selections"][1] == [
            {"rank": 5, "discovered": 1, "reason": "pending_terms", "sought": ["drift"]}]


def test_snippet_cannot_displace_exact_object_or_reorder_closed_pool(monkeypatch):
    q = "calibration，正文必须包含“quartz”和“drift”"
    hits = [dict(url=URLS[0], title="Different", snippet="quartz drift"), dict(url=URLS[1], title="Report")]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: dict(ok=True, results=hits))
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, title="Report", status=200,
                        markdown="calibration quartz drift", meta={"final_url": u}))
    one = dr.deep_research(q, target="Report", max_fetch=1)
    assert one["evidence"]["assessment"]["supported_by"] == [URLS[1]]
    closed = dr.deep_research(q, sources=URLS[:4], max_fetch=3)
    assert [r["url"] for r in closed["fetched"]] == URLS[:3]


@pytest.mark.parametrize("gap,found", [("\n", True), ("\r\n  ", True), ("\n\n", False), (" no ", False),
                                       ("", False), ("\n# ", False), (" \n \n ", False)])
def test_soft_wrap_is_localized_in_original_coordinates(monkeypatch, gap, found):
    body = "先前的文字\nOnly one writer at" + gap + "a time is allowed."
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, status=200, markdown=body, meta={"final_url": u}))
    q = "calibration，正文必须包含“at a time”"
    d = dr.deep_research(q, sources=URLS[:1])
    a = d["evidence"]["assessment"]
    assert bool(a["supported_by"]) == found
    if found:
        point, = a["checks"][-1]["points"]
        assert point["match"] == "soft_wrap"
        assert body[point["start"]:point["end"]] == point["excerpt"]
        assert "跨行核对" in research(q, sources=URLS[:1], brief=True)


@pytest.mark.parametrize("outcome", ["hit", "down", "hint", "menu"])
def test_noisy_pool_does_not_prevent_fragment_search_or_lose_fallback(monkeypatch, outcome):
    queries, reads = [], []
    q = "只在 sample.example 查 冬季 偏差 Catalog，正文必须包含“phase”和“shift”，最多读 2 页"

    def search(query, **opts):
        queries.append(query)
        if len(queries) == 1:
            return dict(ok=True, results=[dict(url=u, snippet="phase shift" if outcome == "hint" else "")
                                          for u in URLS[:3]])
        if outcome == "down":
            return dict(ok=False, error="failed")
        return dict(ok=True, results=[dict(url=URLS[4], snippet="" if outcome == "menu" else "phase shift"),
                                      dict(url="https://other.example/", snippet="phase shift")])

    def read(url, **opts):
        reads.append(url)
        assert url in URLS and opts["exact_url"] and opts["respect_robots"]
        body = "unrelated document" if url == URLS[0] else "winter phase shift"
        if outcome == "menu" and url == URLS[0]:
            return Page(url=url, status=200, markdown=body, links=[URLS[1]], meta={"final_url": url})
        return Page(url=url, status=200, markdown=body, meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research(q, max_fetch=1, rounds=3)
    assert len(queries) == (1 if outcome == "hint" else 2)
    if outcome != "hint":
        assert queries[-1] == "site:sample.example Catalog phase shift"
    expected = URLS[4] if outcome in {"hit", "menu"} else URLS[1]
    assert reads == [URLS[0], expected]
    assert d["evidence"]["assessment"]["supported_by"] == [expected]
    assert d["query"] == q


@pytest.mark.parametrize("mode", ["change", "english", "one", "wrong", "neighbor", "redirect", "denied"])
def test_pinned_manual_and_contrasting_release(monkeypatch, mode):
    limit = 1 if mode == "one" else 2
    q = f"只在 sample.example 查 Atlas 1.2 maps Tile.scale 如何选择，最多读 {limit} 页"
    pin = "https://sample.example/fr/1.2/maps.html"
    latest = "https://sample.example/latest/maps.html"
    reads = []
    pool = [latest, "https://sample.example/1.2/tutorial.html", pin]
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=[dict(url=u) for u in pool]))

    def read(url, **opts):
        reads.append(url)
        assert opts["respect_robots"]
        version = "1.2.9" if url == pin and mode != "wrong" else "1.20.0"
        target = latest if mode == "redirect" else url
        key = "scales" if mode == "neighbor" and url == pin else "scale"
        body = f"Tile.{key}[¶](#maps.Tile.{key})\n\nScale the tile.\n"
        if url == latest:
            body += "Changed in version 1.8: New units.\n" if mode == "english" else "在 1.8 版本发生变更: 新单位。\n"
        body += "Tile.height[¶](#maps.Tile.height)\n\nChanged in version 1.5: other field."
        if mode == "denied" and url == pin:
            return Page(url=url, status=451, error="robots")
        return Page(url=url, status=200, markdown=body, title=f"maps — Atlas {version}", meta={"final_url": target})

    monkeypatch.setattr(dr, "fetch", read)
    d = dr.deep_research(q, max_fetch=2, rounds=2)
    a = d["evidence"]["assessment"]
    assert reads == [pin, latest][:limit]
    if mode in {"wrong", "neighbor", "redirect", "denied"}:
        assert not a["supported_by"] and not d["ok"]
        return
    assert a["supported_by"] == [pin]
    assert a["status"] == "entry_located"
    points = a["checks"][0]["points"]
    assert len(points) == limit and "other field" not in points[0]["excerpt"]
    if limit == 2:
        assert points[1]["changed_in"] == "1.8" and not points[1]["pinned"]
        from wsc.search.brief import render_brief
        assert "不能直接套用" in render_brief(d)


def test_manual_empty_pool_researches_identifier_once(monkeypatch):
    queries = []

    def search(query, **opts):
        queries.append(query)
        return dict(ok=True, results=[])

    monkeypatch.setattr(dr, "federated_search", search)
    d = dr.deep_research("只在 sample.example 查 Atlas 1.2 maps Tile.scale 如何选择", rounds=4)
    assert len(queries) == 2
    assert queries[-1] == 'site:sample.example Atlas "1.2" maps "Tile.scale"'
    assert not d["ok"] and not d["evidence"]["assessment"]["supported_by"]


@pytest.mark.parametrize("release", ["2.0", "1.8", "1.10", "4.0", "1.10.1"])
def test_generated_reference_recovers_later_change_only_within_versions(monkeypatch, release):
    reads = []

    def read(url, **opts):
        assert opts["respect_robots"] and opts["exact_url"]
        reads.append(url)
        old = "/1.10/" in url
        v = "1.10" if old else "2.2"
        change = "1.2" if old else release
        body = ('tools.example(*x*)[[source]](https://other.example/x)[#](#numpy.tools.example "Link")\n\n'
                f"Example.\nChanged in version {change}: New\nbehavior.\n\n"
                "tools.other()[#](#numpy.tools.other)\nChanged in version 2.1: wrong")
        return Page(url=url, status=200, markdown=body, title=f"NumPy v{v} Manual", meta={"final_url": url})

    monkeypatch.setattr(dr, "fetch", read)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: pytest.fail("unnecessary search"))
    q = "只在 numpy.org 查 NumPy 1.10 numpy.tools.example 默认值，最多读 2 页"
    d = dr.deep_research(q, max_fetch=2, rounds=3)
    assert reads == [f"https://numpy.org/doc/{v}/reference/generated/numpy.tools.example.html"
                     for v in ("1.10", "stable")]
    assert d["evidence"]["assessment"]["supported_by"] == reads[:1]
    if release == "2.0":
        note = d["evidence"]["later_change"]
        assert note["comparison"] == reads[1] and note["requested"] == reads[0]
        assert note["excerpt"].endswith("New\nbehavior.")
    else:
        assert "later_change" not in d["evidence"]


def test_generated_scope_does_not_expand_to_similar_domain_or_zero_reads(monkeypatch):
    from wsc.search.editions import ManualEntry
    item = ManualEntry.parse("NumPy 1.26 numpy.tools.example")
    assert not item.routes(("numpy.org.example",))
    assert not item.routes(())
    monkeypatch.setattr(dr, "fetch", lambda *a, **k: pytest.fail("no budget"))
    monkeypatch.setattr(dr, "federated_search", lambda *a, **k: dict(ok=True, results=[]))
    d = dr.deep_research("只在 numpy.org 查 NumPy 1.26 numpy.tools.example，最多读 0 页")
    assert not d["evidence"]["assessment"]["reads"]
