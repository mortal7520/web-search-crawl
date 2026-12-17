import json
from types import SimpleNamespace

import pytest

from wsc.fetch import router
from wsc.fetch.distill import distill_response
from wsc.store.docs_media import read_document
from wsc.surfaces.mcp_crawl import crawl_doc


URL = "https://example.org/talk"
VTT = """WEBVTT

NOTE not spoken

00:00:01.025 --> 00:00:02.100
<v Lin>not <i>yet</i>

00:00:02.101 --> 00:00:03.800
<v Lin>ready &amp; waiting

00:00:04.800 --> 00:00:05.800
ready
"""


def test_vtt(tmp_path):
    p = tmp_path / "a.vtt"
    p.write_text(VTT, encoding="utf-8-sig")
    r = read_document(p, captions=True, find="yet ready")
    assert r["ok"] and not r["audio_verified"]
    assert r["matches"] == [dict(first_cue=1, last_cue=2, start_ms=1025, end_ms=3800,
                                 excerpt="not yet ready & waiting")]
    assert read_document(p, captions=True, find="ready")["total"] == 2
    for phrase in ("Lin", "not spoken", "waiting ready"):
        assert read_document(p, captions=True, find=phrase)["error"] == "caption_not_found"


@pytest.mark.parametrize("change", ["00:00:01.900", "00:00:02.601", "<v Pat>ready"])
def test_do_not_stitch(tmp_path, change):
    p = tmp_path / "a.vtt"
    p.write_text(VTT.replace("<v Lin>ready" if change.startswith("<") else "00:00:02.101", change))
    assert not read_document(p, captions=True, find="yet ready")["ok"]


def test_srt(tmp_path):
    p = tmp_path / "a.srt"
    p.write_text("1\n00:01:01,025 --> 00:01:03,500\n材料尚未\n\n2\n00:01:03,500 --> 00:01:04,333\n归档",
                 encoding="utf8")
    m = read_document(p, captions=True, find="尚未归档")["matches"][0]
    assert (m["start_ms"], m["end_ms"]) == (61025, 64333)
    assert not read_document(p, captions=True, find="已经归档")["ok"]


@pytest.mark.parametrize("bad", [b"\xff", b"garbage", b"WEBVTT\n\n00:90.000 --> 00:92.000\nready",
                                 b"WEBVTT\n\n00:03.000 --> 00:02.000\nready",
                                 b"WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:01.000\n\n00:01.000 --> 00:03.000\nready",
                                 b" " * (2097152+1)])
def test_bad(tmp_path, bad):
    p = tmp_path / "a.vtt"
    p.write_bytes(bad)
    assert not read_document(p, captions=True, find="ready")["ok"]


def mock(monkeypatch, body, status=200):
    calls = []

    def get(u, **opts):
        assert opts["respect_robots"] and opts["exact_url"] and opts["engine"] == "http"
        calls.append(u)
        assert u in {URL, URL+".vtt"}
        return SimpleNamespace(url=u, html=body if u == URL else "", markdown=VTT,
                               meta={"content_type": "text/vtt"}, status=200 if u == URL else status, error="")
    monkeypatch.setattr(router, "fetch", get)
    return calls


def test_media(monkeypatch):
    calls = mock(monkeypatch, '<video data-youtube-id="aaaaaaaaaaa"><track src="talk.vtt"></video>'
                 '<audio><source src="/record.ogg"><track src="/talk.vtt" srclang="en"></audio>')
    r = read_document(URL, captions=True, find="ready")
    assert r["error"] == "select_track" and len(r["tracks"]) == 2 and calls == [URL]
    d = json.loads(crawl_doc(URL, captions=True, find="ready", track=2))
    assert d["ok"] and d["source"] == URL+".vtt" and d["language"] == "en"
    assert d["matches"][0]["playback_url"] == "https://example.org/record.ogg#t=2.101,3.800"
    assert calls == [URL, URL, URL+".vtt"]
    assert read_document(URL, captions=True, find="ready", track=1)["matches"][1]["playback_url"].endswith("&t=4s")


@pytest.mark.parametrize("src", ["//example.org.fake/t", "http://example.org/t", "file:///a", "https://127.0.0.1/",
                                 "talk.vtt?key=hidden", "https://name@example.org/a"])
def test_scoped(monkeypatch, src):
    calls = mock(monkeypatch, f'<video><track src="{src}"></video>')
    r = read_document(URL, captions=True, find="ready")
    assert not r["ok"] and calls == [URL] and "hidden" not in str(r)


def test_budget_and_scope(monkeypatch, tmp_path):
    calls = mock(monkeypatch, '<video><track src="talk.vtt"></video>', 451)
    for opts in [dict(scan=True), dict(page=1), dict(ocr=True), dict(track=0), dict(deep=True)]:
        assert not read_document(URL, captions=True, find="ready", **opts)["ok"]
    assert not read_document(URL, captions=True)["ok"]
    assert not read_document(URL, track=1)["ok"]
    assert not json.loads(crawl_doc("file:///secret.srt", captions=True, find="ready"))["ok"]
    assert not calls
    assert read_document(URL, captions=True, find="ready")["error"] == "robots_denied"
    p = tmp_path / "a.vtt"
    p.write_text(VTT.replace("not <i>yet</i>", "yes " * 10))
    r = read_document(p, captions=True, find="yes")
    assert r["total"] == 10 and r["truncated"] and len(r["matches"]) == 8


def test_vtt_does_not_pass_html_cleaner(monkeypatch):
    assert distill_response(VTT, content_type="text/vtt; charset=utf-8")[1] == VTT.strip()
    calls = mock(monkeypatch, "")
    assert read_document(URL+".vtt", captions=True, find="ready")["ok"]
    assert calls == [URL+".vtt"]
