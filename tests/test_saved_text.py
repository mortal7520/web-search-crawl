"""A new local question must not expand a receipt, re-fetch text, or change its original verdict."""
import importlib
import json

import pytest

from wsc.kernel import archive
from wsc.kernel.models import Page
from wsc.search import history
from wsc.search.brief import render_brief
from wsc.surfaces.cli import main
from wsc.surfaces.mcp_search import research

dr = importlib.import_module("wsc.search.deep_research")
NAME = "Forest index"
URL = "https://atlas.example/guide"
ALSO = URL + "/more"
LIMITS = "The desktop edition supports Docker only on Linux."
TEXT = "# Forest index\r\n\r\n" + "Details of the index.\r\n" * 310 + "\r\n" + LIMITS


@pytest.fixture
def vault(monkeypatch, tmp_path):
    monkeypatch.setattr(archive, "ARCHIVE_DIR", tmp_path)
    monkeypatch.setattr(history, "_ROOT", tmp_path / "research")
    monkeypatch.setenv("WSC_MCP_TRANSPORT", "stdio")
    bodies = {URL: TEXT, ALSO: "[desktop edition](https://atlas.example/download)"}
    calls = []

    def fetch(url, **kw):
        assert kw["respect_robots"] and kw["exact_url"]
        calls.append(url)
        text = bodies[url]
        ref = archive.store_markdown_blob(text)
        return Page(url=url, status=200, markdown=text, meta={"final_url": url, "archive_ref": ref})

    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr, "federated_search", lambda *a, **kw: pytest.fail("unexpected search"))
    return bodies, calls


def save(urls=(URL,), **kw):
    return dr.deep_research(NAME, sources=list(urls), track="new", **kw)["tracking"]["ref"]


def check(ref, terms, urls=(URL,), **kw):
    return dr.deep_research(NAME, sources=list(urls), recall=ref, check_saved=terms, **kw)


def test_cli_and_mcp_check_beyond_preview_without_changing_history(vault, capsys, tmp_path):
    _, calls = vault
    ref = save()
    frozen = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    terms = ["Docker", "Linux", "Windows"]
    args = ["research", NAME, "--source", URL, "--recall", ref]
    assert main(args) == 0
    old = json.loads(capsys.readouterr().out)["tracking"]
    assert "inspection" not in old
    for term in terms:
        args.extend(["--check-saved", term])
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == json.loads(research(NAME, sources=[URL], recall=ref, check_saved=terms))
    row = result["tracking"]
    assert row["outcome"] == old["outcome"] and row["basis"] == old["basis"]
    assert row["inspection"]["entailment"] == "unverified_without_model"
    assert row["inspection"]["checked"] == row["inspection"]["total"] == 1
    scan = row["changes"][0]["inspection"]
    assert scan["unlocated"] == ["Windows"] and row["inspection"]["state"] == "complete"
    point, = scan["anchors"]
    assert point["anchor_verified"] and point["terms"] == terms[:2]
    assert point["start"] > 6000 and TEXT[point["start"]:point["end"]] == point["excerpt"] == LIMITS
    brief = render_brief(result)
    assert "已查 1/1" in brief and "含义待核" in brief and LIMITS in brief
    assert calls == [URL] and frozen == {p: p.read_bytes() for p in tmp_path.rglob("*.md")}


def test_reusable_body_and_link_label_are_not_equivalent(vault):
    _, calls = vault
    ref = save([URL, ALSO])
    row = check(ref, ["desktop edition"], [ALSO, URL])["tracking"]
    assert row["inspection"]["checked"] == 2
    hits = {}
    for i, item in enumerate(row["changes"], 1):
        anchor, = item["inspection"]["anchors"]
        assert anchor["citation"] == i
        hits[item["after"]["url"]] = anchor["role"]
    assert hits == {URL: "criterion", ALSO: "link_label"}
    assert sorted(calls) == sorted([URL, ALSO])


@pytest.mark.parametrize("bad", ["", [" "], ["bad\nterm"], ["a" * 161], ["x"] * 9, [12], "word", []])
def test_cannot_use_check_as_an_online_query(vault, bad):
    ref = save()
    assert not check(ref, bad)["ok"]
    assert not dr.deep_research(NAME, sources=[URL], check_saved=["Docker"])["ok"]
    assert vault[1] == [URL]


def test_same_checklist_and_dedicated_process_required(vault, monkeypatch):
    ref = save(needs=["editions"])
    assert check(ref, ["Linux"])["error"] == "different_research_scope"
    assert not check(ref, ["Linux"], [ALSO], needs=["editions"])["ok"]
    assert check(ref, ["Linux"], needs=["editions"])["tracking"]["inspection"]["checked"] == 1
    monkeypatch.setenv("WSC_MCP_TRANSPORT", "http")
    result = json.loads(research(NAME, sources=[URL], recall=ref, needs=["editions"], check_saved=["Linux"]))
    assert result["error"] == "dedicated_stdio_required"
    assert vault[1] == [URL]


@pytest.mark.parametrize("option", [{"max_reads": 0}, {"max_fetch": 0}, {"limit": 0}])
def test_zero_budget_reads_only_the_receipt(vault, monkeypatch, option):
    ref = save()
    read_blob = history.read_markdown_blob

    def guard(*a, **kw):
        assert kw["archive_dir"] == history._ROOT
        return read_blob(*a, **kw)

    monkeypatch.setattr(history, "read_markdown_blob", guard)
    row = check(ref, ["Linux"], **option)["tracking"]
    assert row["inspection"]["checked"] == 0
    assert row["changes"][0]["inspection"] == {"state": "budget"}


@pytest.mark.parametrize("changed,expected", [("", "unavailable"), ("replacement text", "digest_mismatch")])
def test_unavailable_text_is_never_a_negative_observation(vault, tmp_path, changed, expected):
    ref = save()
    blob, = (tmp_path / "blobs").rglob("*.md")
    blob.write_text(changed, encoding="utf-8")
    result = check(ref, ["Linux"])
    assert result["tracking"]["changes"][0]["inspection"] == {"state": expected}
    assert "未查正文" in render_brief(result)
    assert vault[1] == [URL]


def test_untrusted_text_and_old_unscoped_receipts(vault, monkeypatch):
    vault[0][URL] = "Index export https://atlas.example/data?token=FAKE_EXAMPLE can be deferred."
    ref = save()
    result = check(ref, ["export"])
    assert "FAKE_EXAMPLE" not in json.dumps(result)
    assert result["tracking"]["changes"][0]["inspection"]["unlocated"] == ["export"]
    assert "未定位到可展示的原文" in render_brief(result)
    legacy = history._read(ref)
    del legacy["outcome"]
    monkeypatch.setattr(history, "read_markdown_blob", lambda *a, **kw: pytest.fail("unexpected read"))
    saved = history.recalled(ref, legacy, terms=("export",), budget=1)
    assert saved["changes"][0]["inspection"] == {"state": "limited_scope"}


@pytest.mark.parametrize("required", ["version", "section", "signature", "target", "manual_entry", "proposal"])
def test_special_proofs_are_not_upgraded_to_unrestricted_text_checks(vault, monkeypatch, required):
    ref = save()
    data = history._read(ref)
    data["outcome"]["required"] = required
    monkeypatch.setattr(history, "read_markdown_blob", lambda *a, **kw: pytest.fail("unexpected read"))
    record = history.recalled(ref, data, terms=("Linux",), budget=1)
    assert record["inspection"]["checked"] == 0


def test_partial_check_cannot_look_like_complete_saved_coverage(vault):
    ref = save([URL, ALSO])
    result = check(ref, ["Docker"], [URL, ALSO], max_reads=1)
    row = result["tracking"]
    assert row["inspection"]["state"] == "partial" and row["inspection"]["total"] == 2
    assert [c["inspection"]["state"] for c in row["changes"]] == ["checked", "budget"]
    assert "已查 1/2" in render_brief(result)
    assert len(vault[1]) == 2


def test_no_snapshot_or_wrong_address_cannot_grant_archive_access(vault, monkeypatch):
    ref = save()
    data = history._read(ref)
    page, = data["pages"].values()
    monkeypatch.setattr(history, "read_markdown_blob", lambda *a, **kw: pytest.fail("unexpected read"))
    page["url"] = ALSO
    result = history.recalled(ref, data, terms=("Docker",), budget=1)
    assert result["changes"][0]["inspection"] == {"state": "not_archived"}
    page["url"] = URL
    page["archive_ref"] = ""
    result = history.recalled(ref, data, terms=("Docker",), budget=1)
    assert result["inspection"]["state"] == "unavailable"


def test_different_case_and_link_only_are_not_body_proof(vault):
    ref = save([ALSO])
    row = check(ref, ["Desktop edition", "desktop edition"], [ALSO])["tracking"]
    scan = row["changes"][0]["inspection"]
    assert scan["unlocated"] == ["Desktop edition"]
    assert scan["anchors"][0]["role"] == "link_label"
    assert scan["anchors"][0]["terms"] == ["desktop edition"]
