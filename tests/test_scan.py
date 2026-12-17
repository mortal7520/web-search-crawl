"""OCR witnesses remain unverified and respect file and page boundaries."""
import json

import pytest

from wsc.store import scan
from wsc.store.docs_media import convert_document
from wsc.surfaces.mcp_crawl import crawl_doc


def sheet(n, *lines):
    return dict(number=n, width=700, height=500, lines=[
        dict(words=[dict(text=t, x=400+i*22, y=100+j*40, w=20, h=22) for i, t in enumerate(words)])
        for j, words in enumerate(lines)])


def result(*pages, count=None):
    return dict(count=count or len(pages), language="zh-Hans-CN", pages=list(pages))


def test_ocr_boxes_and_scope():
    data = result(sheet(1), sheet(2, "材料尚未归档"))
    d = scan.locate(data, "尚未", column="right")
    assert d["ok"] and not d["verified"] and d["empty_pages"] == [1]
    assert d["matches"] == [dict(page=2, column="right", raster=[700, 500], box=[444, 100, 486, 122],
                                  basis="ocr_candidate")]
    assert not scan.locate(data, "尚未", column="left")["ok"]
    assert not scan.locate(data, "已经")["ok"]
    assert not scan.locate(result(sheet(1, "尚", "未")), "尚未")["ok"]
    assert scan.locate(result(sheet(1, ["Deep", "Learning"])), "Deep Learning")["ok"]


def test_bounds():
    d = scan.locate(result(*[sheet(i) for i in range(1, 9)], count=9), "x")
    assert d["truncated"] and d["error"] == "no_ocr_text"
    assert scan.locate(result(sheet(9, "关键字"), count=9), "关键字", page=9)["ok"]
    assert scan.locate(result(sheet(1, "字" * 12)), "字")["truncated"]
    assert not scan.locate(result(sheet(2, "字")), "字")["ok"]


def test_mcp_guard_and_no_shell_interpolation(tmp_path, monkeypatch):
    root = tmp_path / "allowed"
    root.mkdir()
    allowed = root / "中文 '$x; test.png"
    allowed.write_bytes(b"fixture")
    other = tmp_path / "outside.png"
    other.write_bytes(b"fixture")
    monkeypatch.setenv("WSC_DOC_ROOTS", str(root))
    calls = []

    def recognize(path, page):
        calls.append(path)
        return result(sheet(1, "匹配词"))

    monkeypatch.setattr(scan, "recognize", recognize)
    for path in (str(other), "https://example.org/file.png", other.as_uri()):
        assert not json.loads(crawl_doc(path, scan=True, find="匹配"))["ok"]
    assert not calls
    assert json.loads(crawl_doc(str(allowed), scan=True, find="匹配"))["ok"]
    assert calls == [allowed.resolve()]


@pytest.mark.parametrize("options", [dict(ocr=True), dict(deep=True), dict(page=0), dict(column="bad"), dict(find="")])
def test_invalid_before_worker(tmp_path, monkeypatch, options):
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"fixture")
    monkeypatch.setattr(scan, "recognize", lambda *a: pytest.fail("no OCR expected"))
    assert not convert_document(path, scan=True, **{"find": "needle", **options})["ok"]
