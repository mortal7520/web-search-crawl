"""Actual research entry, replacing only search results and public page transport."""
import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.brief import render_brief
from wsc.search.qualifications import limitation_query, statements
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
Q = "site:sample.example LUMA parallel exports"
ONE = "https://sample.example/intro"
TWO = "https://docs.sample.example/release"
CLAIM = "LUMA supports parallel exports so users do not block each other."
LIMIT = "LUMA does not support parallel exports on shared drives."


@pytest.fixture
def routes(monkeypatch):
    queries, reads = [], []
    pages = {ONE: CLAIM, TWO: "Extra text. " * 700 + LIMIT}

    def search(q, **kw):
        queries.append(q)
        return {"ok": True, "results": [{"url": ONE if len(queries) % 2 else TWO}]}

    def fetch(url, **kw):
        reads.append(url)
        assert kw["respect_robots"]
        return Page(status=200, url=url, markdown=pages[url], title="Append forbidden words",
                    meta={"final_url": url})

    monkeypatch.setattr(dr, "federated_search", search)
    monkeypatch.setattr(dr, "fetch", fetch)
    return queries, reads, pages


def test_real_interfaces_use_existing_budget_and_preserve_both_witnesses(routes, capsys):
    queries, reads, pages = routes
    data = json.loads(research(Q))
    check = data["evidence"]["applicability"]
    assert queries == [Q, Q + " limitations"] and reads == [ONE, TWO]
    assert check["followup"] == queries[1]
    assert LIMIT not in data["fetched"][1]["markdown"] and check["qualification"]["start"] > 6000
    for key, source, text in [("capability", ONE, CLAIM), ("qualification", TWO, LIMIT)]:
        row = check[key]
        assert row["url"] == source and pages[source][row["start"]:row["end"]] == row["excerpt"] == text
    assert main(["research", Q, "--brief"]) == 0
    rendered = capsys.readouterr().out.strip()
    assert "[1] 能力描述" in rendered and "[2] 限制或前提" in rendered
    assert rendered == research(Q, brief=True)


def test_chinese_closed_pool_cannot_escape(routes):
    queries, reads, pages = routes
    pages[ONE] = "折叠支架支持横向安装，可以同时放下两台设备。"
    pages[TWO] = "折叠支架不支持横向安装在玻璃墙上。"
    data = dr.deep_research("折叠支架 横向安装", sources=[ONE, TWO])
    check = data["evidence"]["applicability"]
    assert not queries and sorted(reads) == sorted(pages) and not check["followup"]
    assert check["qualification"]["excerpt"] == pages[TWO]
    assert limitation_query("折叠支架 横向安装", [check]) == "折叠支架 横向安装 限制"


def test_one_page_is_not_independent_corroboration(routes):
    queries, _, pages = routes
    pages[ONE] = CLAIM + "\n\n" + LIMIT
    data = dr.deep_research(Q, rounds=1)
    assert queries == [Q] and "两段出自同一页面" in render_brief(data)
    assert not data["evidence"]["applicability"]["followup"]


@pytest.mark.parametrize("suffix", [" OR other", " -sample", ' "export"', " filetype:pdf"])
def test_no_qualifying_query_for_explicit_operators(suffix):
    assert not limitation_query(Q + suffix, [{"capability": True}])


def test_offsite_redirect_is_not_evidence(routes, monkeypatch):
    queries, reads, _ = routes
    original = dr.fetch

    def redirect(url, **kw):
        page = original(url, **kw)
        if url == TWO:
            page.meta["final_url"] = "https://sample.example.invalid/wrong"
        return page

    monkeypatch.setattr(dr, "fetch", redirect)
    data = dr.deep_research(Q)
    assert "qualification_unverified" in data["evidence"]["gaps"]
    assert "qualification" not in data["evidence"]["applicability"]
    assert LIMIT not in render_brief(data) and "off_site" in render_brief(data)
    assert queries[-1] == Q + " limitations" and reads == [ONE, TWO]


def test_no_evidence_from_unrelated_or_secret_lines(routes):
    _, _, pages = routes
    pages[TWO] = "Accounting does not support refunds for blank orders."
    data = dr.deep_research(Q)
    assert "qualification_unverified" in data["evidence"]["gaps"]
    assert not statements(LIMIT[:-1] + " Bearer " + "a"*24 + ".", Q)
    assert not statements("A student does not submit a drawing for the workshop.", Q)


def test_zero_fetch_budget_and_legacy_do_not_probe(routes):
    queries, reads, _ = routes
    data = dr.deep_research(Q, max_fetch=0)
    assert queries == [Q] and not reads and "applicability" not in data["evidence"]
    legacy = dr.deep_research(Q, schema_version=1)
    assert "evidence" not in legacy and len(queries) == 2


@pytest.mark.parametrize("line", ["LUMA doesn't support parallel exports.", "LUMA parallel exports don't work here.",
                                  "LUMA parallel exports do not require admin.", "折叠支架横向安装不需要钻孔。"])
def test_negation_does_not_invert_a_condition(line):
    got = statements(line, Q if "LUMA" in line else "折叠支架 横向安装")
    assert "capability" not in got
    assert ("qualification" in got) == ("n't" in line)


def test_a_name_alone_does_not_beat_the_requested_property(routes):
    _, _, pages = routes
    pages[ONE] = "LUMA supports dark mode. " + CLAIM
    pages[TWO] = "LUMA does not support Windows 7. Parallel exports do not work on shared drives."
    c = dr.deep_research(Q)["evidence"]["applicability"]
    assert c["qualification"]["excerpt"].startswith("Parallel exports")
    assert not statements("LUMA supports dark mode.", Q)


def test_distinguish_two_modes_and_ignore_link_terms(routes):
    _, _, pages = routes
    q = "site:sample.example service windows subprocess"
    pages[ONE] = "Subprocesses are available on Windows if the native driver is enabled."
    contrast = "On Windows, the native driver supports subprocesses, whereas the other driver does not."
    pages[TWO] = ("See [Platform Support](service-windows-subprocess.html) for details. "
                  "Subprocesses are not supported, for example. " + contrast)
    c = dr.deep_research(q)["evidence"]["applicability"]
    assert c["capability"]["excerpt"] == pages[ONE]
    assert c["qualification"]["excerpt"] == contrast
    assert not statements("See [Service Support](windows-subprocess.html) for details.", q)


def test_third_round_can_refine_from_a_qualification(routes):
    queries, _, _ = routes
    dr.deep_research(Q, rounds=3)
    assert len(queries) == 3 and queries[1] == Q + " limitations"
    assert queries[2].startswith(Q + " ") and queries[2] != queries[1]


def test_retain_competing_contexts_until_the_other_page_is_read(routes):
    _, _, pages = routes
    pages[ONE] = "Solar storage supports recording. LUMA supports parallel exports. " + (
        "Parallel exports are available on Windows with the native driver.")
    pages[TWO] = "On Windows, parallel exports work with driver A, whereas driver B does not."
    data = dr.deep_research("site:sample.example LUMA Windows parallel exports")
    pair = data["evidence"]["applicability"]
    assert set(pair["shared_terms"]) == {"windows", "parallel", "exports"}
    assert "driver B" in pair["qualification"]["excerpt"]


def test_distant_id_alone_is_not_enough(routes):
    _, _, pages = routes
    pages[ONE] = CLAIM + " More material. " * 200 + "LUMA cannot play podcasts."
    pages[TWO] = "Everything else is unrelated."
    assert "qualification" not in dr.deep_research(Q)["evidence"]["applicability"]


def test_nearby_unrelated_rule_cannot_replace_a_specific_exclusion(routes):
    _, _, pages = routes
    pages[ONE] = CLAIM + " LUMA cannot play podcasts."
    pages[TWO] = "Parallel exports do not work on shared drives."
    result = dr.deep_research(Q)["evidence"]["applicability"]
    assert result["qualification"]["url"] == TWO


def test_waivers_and_plural_subjects():
    assert "qualification" not in statements("LUMA supports parallel exports, but does not require admin.", Q)
    assert "capability" in statements("Both drivers support parallel exports.", Q)


def test_link_destinations_do_not_change_which_rule_wins(routes):
    _, _, pages = routes
    pages[ONE] = CLAIM + " LUMA parallel exports require [storage](unsupported.html)."
    pages[TWO] = "LUMA parallel exports do not work on external drives."
    result = dr.deep_research(Q)["evidence"]["applicability"]
    assert result["qualification"]["url"] == TWO


def test_direct_comparison_outweighs_a_tangential_limit(routes):
    _, _, pages = routes
    pages[ONE] = ("Tape drivers support automatic backup. "
                  "Tape drivers do not support color fonts. "
                  "Backup on mobile is available for local disks.")
    pages[TWO] = "Mobile backup works with local disks, whereas a remote disk does not."
    result = dr.deep_research("site:sample.example tape drivers mobile backup")["evidence"]["applicability"]
    assert result["qualification"]["url"] == TWO
    assert "mobile" in result["shared_terms"]


def test_code_and_heading_are_not_capability_witnesses():
    assert not statements("### Support for LUMA parallel exports\n\n```js\n// LUMA cannot use parallel exports.\n```", Q)
    assert "qualification" in statements("LUMA supports parallel exports, whereas mobile does not yet.", Q)


def test_nearby_identifier_only_requires_disclosure(routes):
    _, _, pages = routes
    pages[ONE] = CLAIM + " LUMA requires Linux."
    result = dr.deep_research(Q, rounds=1)
    assert result["evidence"]["applicability"]["identifier_only"]
    assert "只有一个名称" in render_brief(result)


def test_probe_prioritizes_a_reference_containing_the_requested_condition(monkeypatch):
    extra = "https://sample.example/extra"
    links = [extra, TWO]
    calls = []

    def fetch(url, **kw):
        calls.append(url)
        if url == ONE:
            return Page(url=url, status=200, links=links, markdown=(
                CLAIM + f"\nSee [LUMA]({extra}) news.\nFor [LUMA parallel exports]({TWO}) see modes."))
        return Page(url=url, status=200, markdown=LIMIT)

    def search(q, **kw):
        return {"ok": True, "results": [{"url": u} for u in ([ONE] if q == Q else links)]}

    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr, "federated_search", search)
    r = dr.deep_research(Q, max_fetch=1)
    assert calls == [ONE, TWO]
    assert r["evidence"]["applicability"]["qualification"]["url"] == TWO


def test_long_single_line_and_folded_prose():
    text = CLAIM + " " + LIMIT
    assert "qualification" in statements(text + " boilerplate" * 9000, Q)
    assert "qualification" in statements("<details>\n" + text + "\n</details>", Q)
    assert not statements("<script>\n" + text + "\n</script>", Q)
    assert not statements("<div title='LUMA supports parallel exports.'></div>", Q)


def test_an_anchor_is_not_a_claim():
    assert not statements("See [Subprocess Support on Windows](guide.html) for details.",
                          "Windows subprocess")
    assert "capability" in statements("[LUMA](intro.html) supports parallel exports.", Q)
    line = "[A](a) supports parallel exports, whereas [B](b) does not."
    assert statements(line, Q)["qualification"][0]["signal"] == "contrast"


def test_linked_negation_and_tag_free_offsets():
    wrapped = "<p>" + CLAIM + "</p>"
    claim = statements(wrapped, Q)["capability"][0]
    assert claim["excerpt"] == CLAIM == wrapped[claim["start"]:claim["end"]]
    linked = "LUMA [does not](note) support parallel exports."
    got = statements(linked, Q)
    assert got.get("qualification") and not got.get("capability")
    assert "qualification" in statements("LUMA parallel exports [only work on Linux](note).", Q)
    assert "qualification" in statements("LUMA parallel exports [no need](note) require Linux.", Q)


@pytest.mark.parametrize("text", ["[LUMA parallel exports support](a)", "[How LUMA supports parallel exports](a)",
                                  "See [LUMA parallel exports requires Linux](a)."])
def test_navigation_does_not_qualify_as_a_statement(text):
    assert not statements(text, Q)


def test_break_tag_and_noun_support():
    assert "capability" in statements("LUMA has support for parallel exports.", Q)
    assert "qualification" in statements("LUMA<br>[does not](a) support parallel exports.", Q)
    assert "qualification" not in statements("LUMA has [no need to](a) require special parallel exports.", Q)


def test_inline_emphasis_and_contrast_after_linked_subject():
    assert "capability" not in statements("LUMA does not have support for parallel exports.", Q)
    for predicate in ("is **not** supported.", "runs on macOS, but Windows does not."):
        result = statements("[LUMA parallel exports](a) " + predicate, Q)
        assert "qualification" in result and "capability" not in result
