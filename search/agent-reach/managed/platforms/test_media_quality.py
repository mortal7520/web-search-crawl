# -*- coding: utf-8 -*-
"""Quality and regression tests for media subtitle extraction and language selection.

Verifies:
1. Track classification into manual, asr, translated, and unknown using verifiable
   signals (e.g. tlang query param, kind=asr) rather than language names.
2. Language selection priority: manual > asr > translated > unknown.
3. Strict preservation of user's requested language: never silently replaces
   requested language with the original video language.
4. Typed error handling for 429 rate limits (no infinite retry).
5. Output envelope backwards compatibility with selected_language and track_kind.
"""

import unittest
from unittest.mock import patch
import json
import tempfile
from pathlib import Path

from managed.platforms import media
from managed.platforms.media import (
    MediaError,
    _classify_tracks,
    _select_language,
    _track_signal,
)


class TestMediaQuality(unittest.TestCase):

    def test_track_signal_detects_tlang_as_translated(self):
        track = {"url": "https://www.youtube.com/api/timedtext?v=abc&kind=asr&lang=en&tlang=es"}
        kind, tlang = _track_signal(track)
        self.assertEqual(tlang, "es")
        self.assertEqual(_classify_tracks([track], automatic=True), "translated")

    def test_track_signal_detects_kind_asr(self):
        track = {"url": "https://www.youtube.com/api/timedtext?v=abc&kind=asr&lang=en"}
        kind, tlang = _track_signal(track)
        self.assertEqual(kind, "asr")
        self.assertIsNone(tlang)
        self.assertEqual(_classify_tracks([track], automatic=True), "asr")

    def test_track_signal_manual_in_subtitles(self):
        track = {"url": "https://www.youtube.com/api/timedtext?v=abc&lang=en"}
        self.assertEqual(_classify_tracks([track], automatic=False), "manual")

    def test_track_signal_bilibili_ai_subtitle(self):
        track = {"url": "https://aisubtitle.hdslb.com/bfs/ai_subtitle/70000.json"}
        kind, _ = _track_signal(track)
        self.assertEqual(kind, "asr")
        self.assertEqual(_classify_tracks([track], automatic=True), "asr")

    def test_track_signal_unverifiable_yields_unknown(self):
        # Empty dict or unparseable items
        self.assertEqual(_classify_tracks([{}], automatic=True), "unknown")

    def test_select_language_prioritizes_manual_over_asr(self):
        # Video with both manual and asr tracks for 'en'
        data = {
            "subtitles": {
                "en": [{"url": "https://example.com/sub?lang=en", "ext": "vtt"}]
            },
            "automatic_captions": {
                "en": [{"url": "https://example.com/sub?kind=asr&lang=en", "ext": "vtt"}]
            },
        }
        selected, automatic, track_kind = _select_language(data, "en")
        self.assertEqual(selected, "en")
        self.assertFalse(automatic)
        self.assertEqual(track_kind, "manual")

    def test_select_language_prioritizes_asr_over_translated(self):
        # Video where 'es' is translated, but 'en' has original asr
        # If user explicitly requests 'es', it must choose 'es' with track_kind='translated'
        data = {
            "subtitles": {},
            "automatic_captions": {
                "en": [{"url": "https://example.com/sub?kind=asr&lang=en", "ext": "vtt"}],
                "es": [{"url": "https://example.com/sub?kind=asr&lang=en&tlang=es", "ext": "vtt"}],
            },
        }
        selected, automatic, track_kind = _select_language(data, "es")
        self.assertEqual(selected, "es")
        self.assertTrue(automatic)
        self.assertEqual(track_kind, "translated")

    def test_select_language_never_silently_replaces_requested_language(self):
        # Video only has 'en' tracks. User requests 'fr'.
        # Must raise subtitles_unavailable, NEVER silently return 'en'.
        data = {
            "subtitles": {
                "en": [{"url": "https://example.com/sub?lang=en", "ext": "vtt"}]
            },
            "automatic_captions": {
                "en": [{"url": "https://example.com/sub?kind=asr&lang=en", "ext": "vtt"}]
            },
        }
        with self.assertRaises(MediaError) as ctx:
            _select_language(data, "fr")
        self.assertEqual(ctx.exception.state, "subtitles_unavailable")

    def test_select_language_matches_base_dialect(self):
        # User requests 'zh', video has 'zh-Hans' manual
        data = {
            "subtitles": {
                "zh-Hans": [{"url": "https://example.com/sub?lang=zh-Hans", "ext": "vtt"}]
            },
            "automatic_captions": {},
        }
        selected, automatic, track_kind = _select_language(data, "zh")
        self.assertEqual(selected, "zh-Hans")
        self.assertFalse(automatic)
        self.assertEqual(track_kind, "manual")

    def test_select_language_same_base_prioritizes_manual_dialect_over_exact_asr(self):
        # User requests 'en'. Video has 'en' as ASR, but 'en-US' as manual.
        # Across the same base, manual must be prioritized over ASR!
        data = {
            "subtitles": {
                "en-US": [{"url": "https://example.com/sub?lang=en-US", "ext": "vtt"}]
            },
            "automatic_captions": {
                "en": [{"url": "https://example.com/sub?kind=asr&lang=en", "ext": "vtt"}]
            },
        }
        selected, automatic, track_kind = _select_language(data, "en")
        self.assertEqual(selected, "en-US")
        self.assertFalse(automatic)
        self.assertEqual(track_kind, "manual")

    def test_video_envelope_contains_track_kind_and_selected_language(self):
        metadata = {
            "id": "dQw4w9WgXcQ",
            "title": "Test Video",
            "uploader": "Test Channel",
            "uploader_id": "test_chan",
            "duration": 120,
            "timestamp": 1700000000,
            "subtitles": {
                "en": [{"url": "https://example.com/sub?lang=en", "ext": "vtt"}]
            },
            "automatic_captions": {},
        }
        vtt_content = (
            "WEBVTT\n\n"
            "00:00:01.000 --> 00:00:04.000\n"
            "Hello world from test subtitle\n"
        )

        def fake_run(cmd, directory, deadline):
            if "--dump-single-json" in cmd:
                return 0, json.dumps(metadata).encode("utf-8"), b""
            # caption retrieval command
            caption_file = Path(directory) / "captions.en.vtt"
            caption_file.write_text(vtt_content, encoding="utf-8")
            return 0, b"", b""

        with patch.object(media, "_command", return_value=["fixture-yt-dlp"]), patch.object(media, "_run", side_effect=fake_run):
            res = media.video(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                validate_url=lambda u: (u, "127.0.0.1"),
                center="/tmp/test-capability-center",
                subtitles=True,
                language="en",
            )
            self.assertEqual(res["state"], "captions")
            self.assertEqual(res["language"], "en")
            self.assertEqual(res["selected_language"], "en")
            self.assertEqual(res["requested_language"], "en")
            self.assertEqual(res["track_kind"], "manual")
            self.assertFalse(res["automatic"])
            self.assertIn("Hello world", res["text"])

    def test_video_rate_limit_429_fails_fast_without_loop(self):
        def fake_run(cmd, directory, deadline):
            return 1, b"", b"ERROR: [youtube] dQw4w9WgXcQ: HTTP Error 429: Too Many Requests"

        with patch.object(media, "_command", return_value=["fixture-yt-dlp"]), patch.object(media, "_run", side_effect=fake_run):
            with self.assertRaises(MediaError) as ctx:
                media.video(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    validate_url=lambda u: (u, "127.0.0.1"),
                    center="/tmp/test-capability-center",
                    subtitles=False,
                )
            self.assertEqual(ctx.exception.state, "rate_limited")
            self.assertIn("429", ctx.exception.reason)


if __name__ == "__main__":
    unittest.main()
