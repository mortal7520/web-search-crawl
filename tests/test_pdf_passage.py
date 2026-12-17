"""Evidence bounds, access checks, and temporary, original two-column fixtures."""

import hashlib
import json
from unittest.mock import MagicMock

import pytest

from wsc.store import docs_media
from wsc.store.pdf_passage import locate
from wsc.surfaces.mcp_crawl import crawl_doc


def _sheet(raw):
    sheet = MagicMock()
    sheet.get_textpage.return_value.get_text_bounded.return_value = raw
    return sheet


def test_bounded_text_positions_discretionary_breaks_and_literal_query():
    raw = "甲. \nTemp\x02late  [v.1]\nNext sentence. 乙。"
    result = locate([_sheet(raw)], "Template [v.1]", None, "full")
    hit, = result["matches"]
    assert raw[hit["start"]:hit["end"]] == "Temp\x02late  [v.1]"
    assert result["markdown"].endswith(raw)
    assert result["markdown"][hit["rendered_start"]:hit["rendered_end"]] == raw
    assert hit["excerpt_sha256"] == hit["text_sha256"]
    assert not locate([_sheet(raw)], "Template [vX1]", None, "full")["ok"]
    assert not locate([_sheet(raw)], "template [v.1]", None, "full")["ok"]
    assert locate([_sheet(raw)], "乙。", None, "full")["ok"]
    assert not locate([_sheet("end"), _sheet("start")], "end start", None, "full")["ok"]


def test_partial_coverage_and_empty_text_never_claim_absence():
    pages = [_sheet(" ")] * 50 + [_sheet("needle")]
    result = locate(pages, "needle", None, "full")
    assert result["truncated"] and result["processed_pages"] == 50
    assert result["empty_pages"] == list(range(1, 51))
    assert not result["ok"] and result["error"] == "no_extractable_text"
    assert locate(pages, "needle", 51, "full")["matches"][0]["page"] == 51
    for number in (0, -1, 52):
        assert locate(pages, "needle", number, "full")["error"] == "page_out_of_range"
    repeated = locate([_sheet("paper " * 10)], "paper", 1, "full")
    assert len(repeated["matches"]) == 8 and repeated["truncated"]
    for hit in repeated["matches"]:
        assert repeated["markdown"][hit["rendered_start"]:hit["rendered_end"]] == "paper " * 10
    with pytest.raises(ValueError):
        locate(pages, " ", 1, "full")


def test_excerpt_bounds_and_digest_cover_the_selected_text():
    raw = "前" * 107 + "Needle" + "后" * 400
    result = locate([_sheet(raw)], "Needle", None, "full")
    hit, = result["matches"]
    assert (hit["excerpt_start"], hit["excerpt_end"]) == (107 - 96, 113 + 384)
    assert result["markdown"].split("\n", 1)[1] == raw[11:497]
    assert hit["text_sha256"] == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert result["empty_pages"] == []


@pytest.fixture
def two_pages(tmp_path):
    import pdf_oxide

    path = tmp_path / "two sheets.pdf"
    (pdf_oxide.DocumentBuilder()
        .page(600, 740).at(30, 580).text("Old form. Do not cite.")
        .at(330, 580).text("New form. Use sheet 19.").done()
        .page(600, 740).at(30, 560).text("New form. Use sheet 23.").done()
        .save(str(path)))
    return path


def test_lookup_does_not_open_remote_or_out_of_root_files(monkeypatch, tmp_path, two_pages, capsys):
    from wsc.surfaces.cli import main

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("WSC_DOC_ROOTS", str(allowed))
    monkeypatch.setattr(docs_media, "run_cmd", lambda *a, **kw: pytest.fail("unexpected process"))
    monkeypatch.setattr(docs_media, "fetch_media_meta", lambda *a, **kw: pytest.fail("unexpected network"))
    for target in (str(two_pages), str(allowed / ".." / two_pages.name), two_pages.as_uri()):
        assert "blocked_path" in json.loads(crawl_doc(target, find="x"))["error"]
    url = "https://example.org/question.pdf"
    expected = "find_requires_local_pdf_text_layer"
    assert json.loads(crawl_doc(url, find="x"))["error"] == expected
    assert main(["doc", url, "--find", "x"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == expected
    for kw in ({"find": ""}, {"find": " "}, {"page": 0}, {"find": "long" * 70},
               {"find": "x", "column": "both"}):
        assert docs_media.convert_document(two_pages, **kw)["error"] == "invalid_pdf_lookup"
    for mode in ("ocr", "deep"):
        assert docs_media.convert_document(two_pages, find="x", **{mode: True})["error"] == expected


def test_lookup_resolves_symlink_before_root_check(monkeypatch, tmp_path, two_pages):
    root = tmp_path / "allowed"
    root.mkdir()
    link = root / "alias.pdf"
    try:
        link.symlink_to(two_pages)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symbolic links requires a Windows privilege")
        raise
    monkeypatch.setenv("WSC_DOC_ROOTS", str(root))
    assert "blocked_path" in json.loads(crawl_doc(str(link), find="x"))["error"]


def test_worker_timeout_never_falls_back_to_unbounded_conversion(monkeypatch, tmp_path):
    def timeout(cmd, **kwargs):
        assert "-I" in cmd and "needle" not in cmd and "needle" in json.loads(kwargs["stdin_bytes"])
        raise TimeoutError()

    monkeypatch.setattr(docs_media, "run_cmd", timeout)
    path = tmp_path / "local.pdf"
    path.touch()
    result = docs_media.convert_document(path, find="needle")
    assert not result["ok"] and result["error"] == "pdf_lookup_timeout"


def test_cli_and_mcp_search_two_page_pdf(tmp_path, monkeypatch, capsys, two_pages):
    from wsc.surfaces.cli import main

    pytest.importorskip("pypdfium2")
    monkeypatch.setenv("WSC_DOC_ROOTS", str(tmp_path))
    path = two_pages
    assert main(["doc", str(path), "--find", "New form", "--column", "right", "--page", "1"]) == 0
    cli = json.loads(capsys.readouterr().out)
    mcp = json.loads(crawl_doc(str(path), find="New form", column="right", page=1))
    assert cli["matches"] == mcp["matches"] and len(mcp["matches"]) == 1
    assert "19" in cli["markdown"] and "Old" not in cli["markdown"]
    multiple = docs_media.convert_document(path, find="New form")
    assert [hit["page"] for hit in multiple["matches"]] == [1, 2]
    assert "23" in multiple["markdown"]
    assert docs_media.convert_document(path)["engine"] == "pdf_oxide_rust"
