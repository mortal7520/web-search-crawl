# -*- coding: utf-8 -*-
"""Unit tests for stdlib podcast feed normalization and shownotes handling."""

import unittest
from managed.platforms import podcast
from managed.platforms.podcast import (
    MAX_FEED_BYTES,
    extract_shownotes_from_html,
    normalize_feed_entries,
    parse_podcast_feed,
)

SAMPLE_PODCAST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>Tech Conversations</title>
    <link>https://example.com/podcast</link>
    <description>A podcast about technology and software architecture.</description>
    <itunes:author>Tech Lead</itunes:author>
    <itunes:image href="https://example.com/cover.jpg"/>
    <item>
      <title>Episode 101: System Resilience</title>
      <link>https://example.com/episode/101</link>
      <guid isPermaLink="false">ep-101-guid</guid>
      <pubDate>Wed, 01 Oct 2026 12:00:00 GMT</pubDate>
      <itunes:duration>01:15:30</itunes:duration>
      <itunes:summary>Short RSS summary about resilience.</itunes:summary>
      <description>&lt;p&gt;Short description.&lt;/p&gt;</description>
      <content:encoded>&lt;div&gt;&lt;h3&gt;Shownotes&lt;/h3&gt;&lt;p&gt;Full detailed shownotes with timestamps and links.&lt;/p&gt;&lt;/div&gt;</content:encoded>
      <enclosure url="https://cdn.example.com/audio/ep101.mp3" length="54321000" type="audio/mpeg"/>
      <podcast:transcript url="https://cdn.example.com/transcripts/ep101.vtt" type="text/vtt"/>
    </item>
    <item>
      <title>Episode 100: Retrospective</title>
      <link>https://example.com/episode/100</link>
      <guid isPermaLink="false">ep-100-guid</guid>
      <pubDate>Wed, 24 Sep 2026 12:00:00 GMT</pubDate>
      <itunes:duration>45:00</itunes:duration>
      <itunes:summary>Looking back at our first 100 episodes.</itunes:summary>
      <enclosure url="https://cdn.example.com/audio/ep100.mp3" length="32100000" type="audio/mpeg"/>
    </item>
    <item>
      <!-- Duplicate of ep 101 -->
      <title>Episode 101: System Resilience (Duplicate)</title>
      <guid isPermaLink="false">ep-101-guid</guid>
      <enclosure url="https://cdn.example.com/audio/ep101.mp3" type="audio/mpeg"/>
    </item>
  </channel>
</rss>
"""


class TestPodcast(unittest.TestCase):

    def test_parse_podcast_feed_channel_and_items(self):
        parsed = parse_podcast_feed(SAMPLE_PODCAST_XML)
        feed = parsed["feed"]
        self.assertEqual(feed["title"], "Tech Conversations")
        self.assertEqual(feed["link"], "https://example.com/podcast")
        self.assertEqual(feed["author"], "Tech Lead")
        self.assertEqual(feed["image"], "https://example.com/cover.jpg")
        self.assertEqual(len(parsed["entries"]), 3)

    def test_xml_size_limit_rejection(self):
        huge_xml = SAMPLE_PODCAST_XML + ("<!-- pad -->" * (MAX_FEED_BYTES // 12 + 10))
        with self.assertRaises(ValueError) as ctx:
            parse_podcast_feed(huge_xml)
        self.assertIn("exceeds maximum size limit", str(ctx.exception))

    def test_url_source_requires_read_callback(self):
        with self.assertRaises(ValueError) as ctx:
            podcast.podcast("https://example.com/feed.xml")
        self.assertIn("read_callback is required for URL sources", str(ctx.exception))

    def test_normalize_feed_entries_deduplication(self):
        parsed = parse_podcast_feed(SAMPLE_PODCAST_XML)
        normalized = normalize_feed_entries(parsed["entries"])
        self.assertEqual(len(normalized), 2)
        ep1 = normalized[0]
        self.assertEqual(ep1["guid"], "ep-101-guid")
        self.assertEqual(ep1["title"], "Episode 101: System Resilience")
        self.assertEqual(ep1["duration_seconds"], 4530)
        self.assertEqual(ep1["audio"]["url"], "https://cdn.example.com/audio/ep101.mp3")
        self.assertTrue(ep1["audio"]["unverified_reference"])

    def test_feedparser_compatibility(self):
        class MockFeedParserDict(dict):
            def __getattr__(self, key):
                return self.get(key)

        feedparser_entries = [
            MockFeedParserDict({
                "id": "fp-1",
                "link": "https://example.com/ep1",
                "title": "Feedparser Episode",
                "summary": "<p>Feedparser summary</p>",
                "published": "Mon, 20 Sep 2026 08:00:00 GMT",
                "content": [{"value": "<div>Rich content from feedparser</div>"}],
                "enclosures": [{"href": "https://cdn.example.com/ep1.mp3", "length": "123456", "type": "audio/mpeg"}],
            })
        ]
        normalized = normalize_feed_entries(feedparser_entries)
        self.assertEqual(len(normalized), 1)
        ep = normalized[0]
        self.assertEqual(ep["guid"], "fp-1")
        self.assertEqual(ep["rss_summary"], "Feedparser summary")
        self.assertEqual(ep["shownotes"], "Rich content from feedparser")
        self.assertEqual(ep["audio"]["url"], "https://cdn.example.com/ep1.mp3")
        self.assertTrue(ep["audio"]["unverified_reference"])

    def test_content_field_separation_and_transcript_boundary(self):
        parsed = parse_podcast_feed(SAMPLE_PODCAST_XML)
        normalized = normalize_feed_entries(parsed["entries"])
        ep1 = normalized[0]
        ep2 = normalized[1]

        self.assertIn("Short RSS summary", ep1["rss_summary"])
        self.assertIn("Full detailed shownotes", ep1["shownotes"])
        self.assertEqual(ep1["transcript"]["url"], "https://cdn.example.com/transcripts/ep101.vtt")
        self.assertTrue(ep1["transcript"]["unverified_reference"])
        self.assertTrue(ep1["has_transcript"])

        self.assertIn("Looking back", ep2["rss_summary"])
        self.assertIsNone(ep2["shownotes"])
        self.assertIsNone(ep2["transcript"])
        self.assertFalse(ep2["has_transcript"])

    def test_content_hash_and_update_detection(self):
        parsed = parse_podcast_feed(SAMPLE_PODCAST_XML)
        entries1 = normalize_feed_entries(parsed["entries"])
        ep100 = entries1[1]

        # Case 1: First time seen -> is_new=True, is_updated=False
        res_new = normalize_feed_entries([parsed["entries"][1]], previous_ids={})
        self.assertTrue(res_new[0]["is_new"])
        self.assertFalse(res_new[0]["is_updated"])

        # Case 2: Same content_hash -> is_new=False, is_updated=False
        prev_map_same = {ep100["id"]: ep100["content_hash"]}
        res_same = normalize_feed_entries([parsed["entries"][1]], previous_ids=prev_map_same)
        self.assertFalse(res_same[0]["is_new"])
        self.assertFalse(res_same[0]["is_updated"])

        # Case 3: Same ID but different content hash -> is_new=False, is_updated=True
        prev_map_stale = {ep100["id"]: "old_different_hash"}
        res_updated = normalize_feed_entries([parsed["entries"][1]], previous_ids=prev_map_stale)
        self.assertFalse(res_updated[0]["is_new"])
        self.assertTrue(res_updated[0]["is_updated"])

    def test_extract_shownotes_from_html(self):
        html_doc = """
        <html>
          <body>
            <div class="header">Podcast Header</div>
            <div class="shownotes">
              <h2>Episode 100 Highlights</h2>
              <p>Timestamp 04:20: Introductions</p>
            </div>
          </body>
        </html>
        """
        extracted = extract_shownotes_from_html(html_doc)
        self.assertIn("Episode 100 Highlights", extracted)
        self.assertNotIn("Podcast Header", extracted)

    def test_shownotes_typed_status_handling(self):
        # Case A: callback returns dict with ok state
        def cb_ok(url):
            return {"state": "read_ok", "text": "Full extracted web text", "content_hash": "hash123"}

        res_ok = podcast.podcast(
            SAMPLE_PODCAST_XML,
            read_callback=cb_ok,
            fetch_shownotes=True,
            max_episodes=2,
        )
        ep100 = res_ok["episodes"][1]
        self.assertEqual(ep100["shownotes"], "Full extracted web text")
        self.assertEqual(ep100["shownotes_status"], "ok")
        self.assertEqual(ep100["shownotes_hash"], "hash123")

        # Case B: callback returns dict with partial state
        def cb_partial(url):
            return {"state": "partial", "text": "Truncated text"}

        res_partial = podcast.podcast(
            SAMPLE_PODCAST_XML,
            read_callback=cb_partial,
            fetch_shownotes=True,
            max_episodes=2,
        )
        ep100_p = res_partial["episodes"][1]
        self.assertEqual(ep100_p["shownotes_status"], "partial")

        # Case D: callback returns fetched_unverified state
        def cb_unverified(url):
            return {"state": "fetched_unverified", "text": "Valid text from unverified SSR fetch"}

        res_unverified = podcast.podcast(
            SAMPLE_PODCAST_XML,
            read_callback=cb_unverified,
            fetch_shownotes=True,
            max_episodes=2,
        )
        ep100_u = res_unverified["episodes"][1]
        self.assertEqual(ep100_u["shownotes"], "Valid text from unverified SSR fetch")
        self.assertEqual(ep100_u["shownotes_status"], "partial")

    def test_shownotes_html_page_navigation_not_treated_as_success(self):
        # Full HTML page with only nav, header, footer - no shownotes container
        nav_only_html = """
        <!DOCTYPE html>
        <html>
          <head><title>Podcast Site</title></head>
          <body>
            <header><div class="logo">My Podcast Network</div></header>
            <nav>
              <ul>
                <li><a href="/">Home</a></li>
                <li><a href="/episodes">All Episodes</a></li>
                <li><a href="/about">About Us</a></li>
                <li><a href="/login">Sign In</a></li>
              </ul>
            </nav>
            <footer>
              <p>&copy; 2026 Podcast Inc. All rights reserved. Privacy Policy.</p>
            </footer>
          </body>
        </html>
        """
        extracted = extract_shownotes_from_html(nav_only_html)
        self.assertEqual(extracted, "")

        def cb_nav(url):
            return nav_only_html

        res = podcast.podcast(
            SAMPLE_PODCAST_XML,
            read_callback=cb_nav,
            fetch_shownotes=True,
            max_episodes=2,
        )
        ep100 = res["episodes"][1]
        self.assertIsNone(ep100["shownotes"])
        self.assertEqual(ep100["shownotes_status"], "unknown")


if __name__ == "__main__":
    unittest.main()
