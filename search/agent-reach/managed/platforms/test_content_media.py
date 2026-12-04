"""Offline article/caption contract tests; no account, network or video downloads."""

import codecs
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import content
import media


YOUTUBE = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
BILIBILI = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
VTT = b"""WEBVTT
Kind: captions
Language: en

NOTE This is not a cue
00:00:00.000 --> 00:00:00.100
Ignore me

first
00:00:01.000 --> 00:00:02.500 align:start position:0%
<v Narrator>Hello &amp; welcome.</v>

00:02.500 --> 00:04.000
<c.green>Second</c> line.
"""
SRT = "1\r\n00:00:01,250 --> 00:00:03,000\r\n你好，世界。\r\n\r\n2\r\n00:00:04,000 --> 00:00:05,500\r\n下一句。\r\n".encode()


class EncodingTests(unittest.TestCase):
    def test_bom_overrides_conflicting_header(self):
        value = "<p>中文 café</p>"
        for encoding in ("utf-8-sig", "utf-16", "utf-32"):
            with self.subTest(encoding=encoding):
                self.assertEqual(content.decode_text(value.encode(encoding), "text/html; charset=gbk"), value)

    def test_http_charset_and_legacy_labels(self):
        value = "<p>中文测试</p>"
        self.assertEqual(content.decode_text(value.encode("gbk"), 'text/html; CHARSET="gb2312"'), value)
        self.assertEqual(content.decode_text(b'<p>\x93caf\xe9\x94</p>', "text/html; charset=iso-8859-1"), '<p>“café”</p>')

    def test_meta_charset_and_http_equiv_attribute_order(self):
        for declaration in ('<meta charset="gbk">', '<meta content="text/html; charset=gb2312" http-equiv="Content-Type">'):
            value = declaration + "<article>中文测试</article>"
            self.assertEqual(content.decode_text(value.encode("gbk")), value)

    def test_invalid_and_nontext_codec_labels_fall_back(self):
        value = '<meta charset="utf-8"><p>naïve 中文</p>'
        for label in ("invented-codec", "base64", "rot13"):
            self.assertEqual(content.decode_text(value.encode(), "text/html; charset=" + label), value)

    def test_unknown_bytes_and_unmarked_utf16_are_readable(self):
        self.assertEqual(content.decode_text(b"caf\xe9"), "café")
        for encoding in ("utf-16-le", "utf-16-be"):
            self.assertEqual(content.decode_text("<p>中文</p>".encode(encoding)), "<p>中文</p>")
        self.assertEqual(content.decode_text(codecs.BOM_UTF8 + b"a\xff"), "a�")


class ArticleTests(unittest.TestCase):
    def test_article_excludes_navigation_hidden_and_related_content(self):
        document = """<html><head><title>Site title</title></head><body>
        <nav>Buy our products</nav><header>Site navigation</header>
        <main><article><header><h1>Actual title</h1></header>
        <p>Readable <b>article</b> text.</p><p>Another paragraph.</p>
        <div hidden>Hidden</div><div style='display: none !important'>Invisible</div>
        <div aria-hidden='true'>Screen hidden</div><aside>Sidebar</aside>
        <div class='related-posts'>Unrelated recommendation</div>
        <script>dangerous()</script><style>body{}</style><footer>Article footer</footer>
        </article></main><footer>Global footer</footer></body></html>"""
        result = content.extract_html(document, "https://example.com/article")
        self.assertEqual(result["text"], "Actual title\nReadable article text.\nAnother paragraph.")
        self.assertEqual(result["title"], "Actual title")
        self.assertEqual(result["extraction"]["method"], "article")
        self.assertFalse(result["extraction"]["metadata_verified"])

    def test_main_content_hint_articlebody_and_plain_fallbacks(self):
        samples = (("<main><p>Main text</p></main>", "main"),
                   ("<div class='entry-content'><p>Post text</p></div>", "content_hint"),
                   ("<article><h1>Heading</h1><div itemprop='articleBody'>Body</div></article>", "article_body"),
                   ("<body><p>Simple text</p></body>", "body"),
                   ("Plain text", "document"))
        for sample, method in samples:
            with self.subTest(method=method):
                self.assertTrue(content.extract_html(sample)["text"])
                self.assertEqual(content.extract_html(sample)["extraction"]["method"], method)

    def test_short_pages_are_preserved_and_shells_left_to_caller(self):
        self.assertEqual(content.extract_html("<article><p>Hello.</p></article>")["text"], "Hello.")
        self.assertEqual(content.extract_html("<p>Please enable JavaScript</p>")["text"], "Please enable JavaScript")

    def test_meta_citation_fields_and_safe_resolved_links(self):
        document = """<head><meta property='og:title' content='Story &amp; evidence'>
        <meta property='article:published_time' content='2026-09-30T12:00:00Z'>
        <meta name='author' content='Reporter'><link rel='canonical alternate' href='/canonical'>
        </head><article><p>Read <a href='../evidence'>source</a> and <a href='../evidence'>again</a>.</p>
        <a href='javascript:run()'>unsafe</a><a href='mailto:a@example.com'>mail</a>
        <a href='https://user:secret@example.com/'>private</a><nav><a href='/nav'>navigation</a></nav></article>"""
        result = content.extract_html(document, "https://example.com/news/story")
        self.assertEqual(result["title"], "Story & evidence")
        self.assertEqual(result["author"], "Reporter")
        self.assertEqual(result["published"], "2026-09-30T12:00:00Z")
        self.assertEqual(result["canonical_url"], "https://example.com/canonical")
        self.assertEqual(result["links"], [{"url": "https://example.com/evidence", "text": "source"}])
        self.assertEqual(result["extraction"]["metadata_sources"]["canonical_url"], "link:canonical")

    def test_jsonld_graph_metadata_and_invalid_json_do_not_become_body(self):
        structured = {"@graph": [{"@type": "Organization", "name": "Publisher"},
                     {"@type": ["Thing", "NewsArticle"], "headline": "Reported headline",
                      "datePublished": "2026-10-01", "author": [{"name": "A"}, {"name": "B"}],
                      "mainEntityOfPage": {"@id": "/report"}}]}
        document = '<script type="application/ld+json">' + json.dumps(structured) + '</script><script type="application/ld+json">invalid</script><article><p>Body.</p></article>'
        result = content.extract_html(document, "https://example.com/")
        self.assertEqual(result["title"], "Reported headline")
        self.assertEqual(result["author"], "A, B")
        self.assertEqual(result["published"], "2026-10-01")
        self.assertEqual(result["canonical_url"], "https://example.com/report")
        self.assertEqual(result["text"], "Body.")

    def test_time_and_byline_exclude_modified_date(self):
        result = content.extract_html("<article><time itemprop='dateModified' datetime='later'>Updated</time><time datetime='2026-09-01'>Published</time><a rel='author'>Writer</a><p>Body</p></article>")
        self.assertEqual(result["published"], "2026-09-01")
        self.assertEqual(result["author"], "Writer")

    def test_malformed_optional_end_tags_and_deep_nesting(self):
        self.assertEqual(content.extract_html("<article><h1>Title</h1><p>First<p>Second</article>")["text"], "Title\nFirst\nSecond")
        result = content.extract_html("<article>" + "<div>" * 1200 + "Deep content" + "</div>" * 1200 + "</article>")
        self.assertEqual(result["text"], "Deep content")

    def test_hidden_long_article_cannot_displace_visible_short_article(self):
        result = content.extract_html("<div hidden><article>" + "Hidden " * 100 + "</article></div><article><p>Visible.</p></article>")
        self.assertEqual(result["text"], "Visible.")

    def test_boolean_attributes_and_nested_main_remain_readable(self):
        document = '<meta http-equiv><main class id><p>Before</p><main><p>Nested</p></main><p>After</p></main>'
        result = content.extract_html(content.decode_text(document.encode()))
        self.assertEqual(result["text"], "Before\nNested\nAfter")

    def test_deep_main_uses_disjoint_roots_without_recursive_rendering(self):
        result = content.extract_html("<main>" * 3000 + "Deep main" + "</main>" * 3000)
        self.assertEqual(result["text"], "Deep main")

    def test_table_and_figure_caption_extraction(self):
        document = ("<article><h1>Report</h1>"
                    "<figure><figcaption>Chart explanation</figcaption></figure>"
                    "<table><tr><th>Col1</th><th>Col2</th></tr><tr><td>Val1</td><td>Val2</td></tr></table>"
                    "</article>")
        result = content.extract_html(document)
        self.assertIn("Chart explanation", result["text"])
        self.assertIn("Col1 Col2", result["text"])
        self.assertIn("Val1 Val2", result["text"])


class CaptionTests(unittest.TestCase):
    def test_vtt_timestamps_entities_settings_and_note_blocks(self):
        cues = media._parse_captions(VTT, "vtt")
        self.assertEqual(cues, [{"start": 1.0, "end": 2.5, "text": "Hello & welcome."},
                                {"start": 2.5, "end": 4.0, "text": "Second line."}])

    def test_srt_bilibili_timestamps_and_unicode(self):
        cues = media._parse_captions(SRT, "srt")
        self.assertEqual(cues[0], {"start": 1.25, "end": 3.0, "text": "你好，世界。"})
        self.assertEqual(cues[1]["end"], 5.5)

    def test_json3_and_invalid_events(self):
        events = [{"tStartMs": 1000, "dDurationMs": 2500, "segs": [{"utf8": "Hello "}, {"utf8": "world"}]},
                  {"tStartMs": "NaN", "dDurationMs": 10, "segs": [{"utf8": "bad"}]},
                  {"tStartMs": -10, "dDurationMs": 20, "segs": [{"utf8": "bad"}]},
                  {"tStartMs": 1000, "segs": [{"utf8": "No duration"}]}]
        self.assertEqual(media._parse_captions(json.dumps({"events": events}).encode(), "json3"),
                         [{"start": 1.0, "end": 3.5, "text": "Hello world"}])

    def test_missing_and_invalid_timestamped_content_is_rejected(self):
        for raw, extension in ((b"WEBVTT\n\nJust plain text", "vtt"),
                               (b"00:99:00.000 --> 00:99:01.000\nInvalid", "vtt"),
                               (b"00:00:04.000 --> 00:00:02.000\nBackwards", "vtt"),
                               (b"not json", "json3"), (b"{}", "json3"), (b"<xml/>", "xml")):
            with self.subTest(raw=raw):
                with self.assertRaises(media.MediaError) as caught:
                    media._parse_captions(raw, extension)
                self.assertEqual(caught.exception.state, "content_error")

    def test_overlapping_identical_cues_merge_without_losing_later_repetition(self):
        text = b"00:00:01.000 --> 00:00:02.000\nEcho\n\n00:00:01.500 --> 00:00:03.000\nEcho\n\n00:00:04.000 --> 00:00:05.000\nEcho"
        cues = media._parse_captions(text, "vtt")
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0]["end"], 3.0)

    def test_character_pagination_preserves_text_and_timestamp_evidence(self):
        cues = media._parse_captions(VTT, "vtt")
        full = media._paginate(cues, 24000, 0)
        pages, offset = [], 0
        while True:
            page = media._paginate(cues, 5, offset)
            pages.append(page["text"])
            self.assertLessEqual(len(page["text"]), 5)
            for cue in page["cues"]:
                self.assertIn("start", cue)
                self.assertGreaterEqual(cue["char_start"], offset)
                self.assertLessEqual(cue["char_end"], offset + 5)
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        self.assertEqual("".join(pages), full["text"])
        self.assertEqual(media._paginate(cues, 5, full["total_chars"] + 1)["text"], "")

    def test_vtt_hours_and_nested_tags(self):
        vtt_long = b"""WEBVTT

01:05:20.100 --> 01:05:25.500
<v Narrator><c.yellow>Long video</c> caption</v>
"""
        cues = media._parse_captions(vtt_long, "vtt")
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]["start"], 3920.1)
        self.assertEqual(cues[0]["end"], 3925.5)
        self.assertEqual(cues[0]["text"], "Long video caption")


class VideoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.center = Path(self.tmp.name)
        executable = self.center / "web-tools/python/bin/yt-dlp"
        executable.parent.mkdir(parents=True)
        executable.write_text("placeholder")
        executable.chmod(0o700)
        self.commands, self.validated = [], []
        self.data = {"id": "jNQXAC9IVRw", "title": "Public video", "channel": "Uploader",
                     "duration": 19, "description": "Public description", "timestamp": 1727740800,
                     "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/caption"}]},
                     "automatic_captions": {"en-orig": [{"ext": "vtt", "url": "https://example.com/auto"}]}}

    def validate(self, url):
        self.validated.append(url)
        return url, "93.184.216.34"

    def run_fake(self, cmd, directory, deadline):
        self.commands.append((cmd, deadline))
        if "--dump-single-json" in cmd:
            return 0, json.dumps(self.data).encode(), b""
        saved = json.loads(Path(cmd[cmd.index("--load-info-json") + 1]).read_text())
        selected = next(iter(saved["subtitles"] or saved["automatic_captions"]))
        extension, raw = ("srt", SRT) if selected.startswith("zh") else ("vtt", VTT)
        (Path(directory) / f"captions.{selected}.{extension}").write_bytes(raw)
        return 0, b"", b""

    def video(self, url=YOUTUBE, **kwargs):
        with patch.object(media, "_run", side_effect=self.run_fake):
            return media.video(url, validate_url=self.validate, center=self.center, **kwargs)

    def test_metadata_contract_and_anonymous_flags(self):
        result = self.video()
        self.assertEqual(result["state"], "read_ok")
        self.assertEqual(result["data"]["duration"], 19)
        self.assertEqual(result["subtitle_languages"], ["en"])
        self.assertEqual(len(self.commands), 1)
        cmd = self.commands[0][0]
        for option in ("--ignore-config", "--no-cookies", "--no-cookies-from-browser", "--no-plugin-dirs", "--no-cache-dir", "--skip-download"):
            self.assertIn(option, cmd)
        self.assertEqual(cmd[cmd.index("--proxy") + 1], "")
        self.assertNotIn("--netrc", cmd)

    def test_actual_caption_download_command_uses_metadata_and_one_budget(self):
        result = self.video(subtitles=True, max_chars=8)
        self.assertEqual(result["state"], "captions")
        self.assertEqual(result["language"], "en")
        self.assertFalse(result["automatic"])
        self.assertEqual(result["text"], "Hello & ")
        self.assertEqual(result["cues"][0]["start"], 1)
        self.assertEqual(result["next_offset"], 8)
        self.assertEqual(len(self.commands), 2)
        cmd = self.commands[1][0]
        for option in ("--no-simulate", "--write-subs", "--write-auto-subs", "--skip-download", "--load-info-json"):
            self.assertIn(option, cmd)
        self.assertEqual(cmd[cmd.index("--sub-langs") + 1], "^en$")
        self.assertEqual(self.commands[0][1], self.commands[1][1])
        self.assertFalse(Path(cmd[cmd.index("--load-info-json") + 1]).exists())

    def test_automatic_language_fallback_is_identified(self):
        self.data["subtitles"] = {}
        result = self.video(subtitles=True)
        self.assertEqual(result["language"], "en-orig")
        self.assertTrue(result["automatic"])

    def test_bilibili_metadata_owner_and_actual_srt_captions(self):
        self.data.update(id="BV1xx411c7mD_p2", title="公开视频", channel=None, uploader="作者",
                         subtitles={"danmaku": [{"ext": "xml"}], "zh-CN": [{"ext": "srt", "data": SRT.decode()}]},
                         automatic_captions={})
        result = self.video(BILIBILI, subtitles=True, language="zh")
        self.assertEqual(result["data"]["platform"], "bilibili")
        self.assertEqual(result["data"]["channel"], "作者")
        self.assertEqual(result["subtitle_languages"], ["zh-CN"])
        self.assertEqual(result["cues"][0]["start"], 1.25)
        self.assertEqual(result["subtitle_format"], "srt")

    def test_no_public_caption_and_no_file_are_typed_failures(self):
        self.data["subtitles"] = {"danmaku": [{"ext": "xml"}]}
        self.data["automatic_captions"] = {}
        with self.assertRaises(media.MediaError) as caught:
            self.video(subtitles=True)
        self.assertEqual(caught.exception.state, "subtitles_unavailable")
        self.assertEqual(len(self.commands), 1)
        self.data["subtitles"] = {"en": [{"ext": "vtt"}]}
        def no_file(cmd, directory, deadline):
            return (0, json.dumps(self.data).encode(), b"") if "--dump-single-json" in cmd else (0, b"", b"")
        with patch.object(media, "_run", side_effect=no_file), self.assertRaises(media.MediaError) as caught:
            media.video(YOUTUBE, validate_url=self.validate, center=self.center, subtitles=True)
        self.assertEqual(caught.exception.state, "subtitles_unavailable")

    def test_rejected_hosts_paths_languages_and_offsets_never_start_extractor(self):
        bad = ("https://youtube.com.evil.example/watch?v=jNQXAC9IVRw", "https://www.youtube.com/playlist?list=abc", "https://www.bilibili.com/", "https://www.bilibili.com/video/BV1xx411c7mD?p=0")
        for url in bad:
            with self.subTest(url=url), self.assertRaises(media.MediaError) as caught:
                self.video(url)
            self.assertEqual(caught.exception.state, "rejected")
        for kwargs in ({"language": "all"}, {"language": "en.*"}, {"language": "en,zh"}, {"offset": -1}, {"max_chars": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(media.MediaError):
                self.video(**kwargs)
        self.assertEqual(self.commands, [])

    def test_url_callback_rejects_before_process_and_normalizes_short_links(self):
        def reject(url):
            raise media.MediaError("network_policy_rejected", "Non-public target")
        with patch.object(media, "_run") as runner, self.assertRaises(media.MediaError):
            media.video(YOUTUBE, validate_url=reject, center=self.center)
        runner.assert_not_called()
        self.video("https://youtu.be/jNQXAC9IVRw?t=3")
        self.assertEqual(self.commands[0][0][-1], YOUTUBE)
        self.assertEqual(self.validated[-1], YOUTUBE)

    def test_bad_extractor_payload_and_failures_are_typed_and_redacted(self):
        for raw in (b"not json", b"[]", b'{"id":"missing-title"}'):
            with patch.object(media, "_run", return_value=(0, raw, b"")), self.assertRaises(media.MediaError) as caught:
                media.video(YOUTUBE, validate_url=self.validate, center=self.center)
            self.assertEqual(caught.exception.state, "content_error")
        with patch.object(media, "_run", return_value=(1, b"", b"HTTP 429 https://example.com/?secret=abc token=private")), self.assertRaises(media.MediaError) as caught:
            media.video(YOUTUBE, validate_url=self.validate, center=self.center)
        self.assertEqual(caught.exception.state, "rate_limited")
        self.assertNotIn("secret=abc", caught.exception.reason)
        self.assertNotIn("private", caught.exception.reason)

    def test_missing_dependency_checks_all_supported_locations(self):
        with patch.object(media.sys, "executable", str(self.center / "empty/python")), \
             patch.object(media.shutil, "which", return_value=None), self.assertRaises(media.MediaError) as caught:
            media.video(YOUTUBE, validate_url=self.validate, center=self.center / "absent")
        self.assertEqual(caught.exception.state, "dependency_missing")

    def test_malformed_optional_metadata_numbers_are_not_json_nan(self):
        self.data.update(duration=float("inf"), timestamp=float("nan"), channel={}, description={})
        result = self.video()
        self.assertIsNone(result["data"]["duration"])
        self.assertIsNone(result["data"]["timestamp"])
        json.dumps(result, allow_nan=False)

    def test_youtube_shorts_live_and_embed_normalization(self):
        for path in ("/shorts/jNQXAC9IVRw", "/embed/jNQXAC9IVRw", "/live/jNQXAC9IVRw"):
            with self.subTest(path=path):
                self.video("https://www.youtube.com" + path)
                self.assertEqual(self.commands[-1][0][-1], YOUTUBE)

    def test_bilibili_part_numbers_validation(self):
        self.data.update(id="BV1xx411c7mD_p5", title="P5", channel="UP", uploader="UP")
        result = self.video("https://www.bilibili.com/video/BV1xx411c7mD?p=5")
        self.assertEqual(result["data"]["id"], "BV1xx411c7mD_p5")
        for bad_p in ("p=0", "p=10001", "p=abc", "p=-1"):
            with self.subTest(bad_p=bad_p), self.assertRaises(media.MediaError) as caught:
                self.video("https://www.bilibili.com/video/BV1xx411c7mD?" + bad_p)
            self.assertEqual(caught.exception.state, "rejected")

    def test_outer_timeout_and_deadline_clamp(self):
        short_timeout = 10.0
        start = time.monotonic()
        self.video(timeout=short_timeout)
        actual_deadline = self.commands[-1][1]
        self.assertLessEqual(actual_deadline, start + short_timeout + 0.5)

        # Invalid timeouts: non-positive, non-finite, bool, string
        for bad_val in (0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, False, "bad", []):
            with self.subTest(timeout=bad_val), self.assertRaises(media.MediaError) as caught:
                self.video(timeout=bad_val)
            self.assertEqual(caught.exception.state, "rejected")

        # Invalid deadlines: non-finite, bool, string
        for bad_val in (float("nan"), float("inf"), float("-inf"), True, False, "bad", {}):
            with self.subTest(deadline=bad_val), self.assertRaises(media.MediaError) as caught:
                self.video(deadline=bad_val)
            self.assertEqual(caught.exception.state, "rejected")

        # Deadline in the past immediately aborts before URL validation or subprocess
        with self.assertRaises(media.MediaError) as caught:
            self.video(deadline=time.monotonic() - 1.0)
        self.assertEqual(caught.exception.state, "extractor_timeout")


class ProcessBudgetTests(unittest.TestCase):
    def test_environment_drops_proxies_and_pythonpath(self):
        with patch.object(media.os, "environ", {"HTTPS_PROXY": "secret", "PYTHONPATH": "secret", "TOKEN": "secret"}):
            env = media._environment()
        for key in ("HTTPS_PROXY", "PYTHONPATH", "TOKEN"):
            self.assertNotIn(key, env)

    def test_real_child_captures_both_pipes_and_reaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = media._run([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"], tmp, time.monotonic() + 3)
        self.assertEqual(result, (0, ("out" + os.linesep).encode(), ("err" + os.linesep).encode()))

    def test_real_child_timeout_and_output_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(media.MediaError) as caught:
                media._run([sys.executable, "-c", "import time; time.sleep(5)"], tmp, time.monotonic() + .1)
            self.assertEqual(caught.exception.state, "extractor_timeout")
            for stream, limit in (("stdout", "MAX_STDOUT"), ("stderr", "MAX_STDERR")):
                with patch.object(media, limit, 100), self.assertRaises(media.MediaError) as caught:
                    media._run([sys.executable, "-c", f"import sys; sys.{stream}.write('x' * 1000)"], tmp, time.monotonic() + 3)
                self.assertEqual(caught.exception.state, "output_limit")

    def test_caption_size_and_symlink_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "captions.en.vtt"
            path.write_bytes(b"x" * 11)
            with patch.object(media, "MAX_CAPTION_BYTES", 10), self.assertRaises(media.MediaError) as caught:
                media._check_files(tmp)
            self.assertEqual(caught.exception.state, "output_limit")
            path.unlink()
            target = Path(tmp) / "caption-target.txt"
            target.touch()
            try:
                path.symlink_to(target)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                # Windows user tokens may lack SeCreateSymbolicLinkPrivilege.
                path.touch()
                with patch.object(Path, "is_symlink", return_value=True), self.assertRaises(media.MediaError) as caught:
                    media._check_files(tmp)
            else:
                with self.assertRaises(media.MediaError) as caught:
                    media._check_files(tmp)
            self.assertEqual(caught.exception.state, "content_error")

    def test_check_files_file_count_and_total_directory_size_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(21):
                (Path(tmp) / f"file_{i}.txt").write_text("ok")
            with self.assertRaises(media.MediaError) as caught:
                media._check_files(tmp)
            self.assertEqual(caught.exception.state, "content_error")

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "large.txt").write_bytes(b"x" * (9 * 1024 * 1024))
            with self.assertRaises(media.MediaError) as caught:
                media._check_files(tmp)
            self.assertEqual(caught.exception.state, "output_limit")


if __name__ == "__main__":
    unittest.main()
