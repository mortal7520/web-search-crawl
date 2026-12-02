"""Contracts exercised through real coordinator entry points, with transport injected."""
import hashlib
import json
from unittest.mock import patch

import platforms as p
import test_platforms as fixtures

FEED = b'''<rss xmlns:podcast="https://podcastindex.org/namespace/1.0" version="2.0"><channel>
<title>Public podcast</title><item><guid>episode-1</guid><title>First</title>
<link>https://example.com/episode</link><description>Summary</description>
<enclosure url="https://example.com/audio.mp3" type="audio/mpeg"/>
<podcast:transcript url="https://example.com/transcript.vtt" type="text/vtt"/>
</item></channel></rss>'''


class IntegrationTests(fixtures.Isolated):
    def test_read_provider_fixed_via_and_deadline_reach_real_reader(self):
        observations = []
        def fetched(*args, **kw):
            observations.append(p.remaining())
            return b'<main><p>Extracted body</p></main>', fixtures.PUBLIC, 'text/html'
        with patch.object(p, 'fetch', side_effect=fetched), patch.object(p, 'validate_url', side_effect=self.fake_validate):
            result = p.adapter('direct', 'read', {'url': fixtures.PUBLIC, 'timeout': 2})
        self.assertEqual(result['text'], 'Extracted body')
        self.assertEqual(result['source']['via'], 'direct')
        self.assertLessEqual(observations[0], 2)

    def test_provider_preserves_network_failure_type(self):
        with patch.object(p, 'fetch', side_effect=p.Failure('rate_limited', 'cooldown', retry_after=10)), patch.object(p, 'validate_url', side_effect=self.fake_validate):
            with self.assertRaises(p.Failure) as error:
                p.adapter('direct', 'read', {'url': fixtures.PUBLIC})
        self.assertEqual(error.exception.state, 'rate_limited')
        self.assertEqual(error.exception.details['retry_after'], 10)

    def test_provider_and_plan_reject_malformed_inputs_with_typed_errors(self):
        for arguments in ([], {'url': fixtures.PUBLIC, 'timeout': 10 ** 1000}):
            with self.assertRaises(p.Failure) as error:
                p.adapter('direct', 'read', arguments)
            self.assertEqual(error.exception.state, 'rejected')
        with self.assertRaises(p.Failure) as error:
            p.run_research({'schema_version': 1, 'questions': [{'id': 'q', 'text': 'Question'}],
                            'urls': [fixtures.PUBLIC], 'budget': {'seconds': 10 ** 1000}})
        self.assertEqual(error.exception.state, 'rejected')

    def test_unsupported_format_or_feed_proxy_never_pretends_structural_success(self):
        with self.assertRaises(p.Failure):
            p._page({'text': 'Unstructured source'}, 100, 0, format='blocks')
        with patch.object(p, 'fetch', side_effect=AssertionError('network for invalid combination')):
            with self.assertRaises(p.Failure):
                p.read(fixtures.PUBLIC, via='jina', kind='rss')

    def test_research_retains_returned_failure_without_reading_a_snippet(self):
        plan = {'schema_version': 1, 'questions': [{'id': 'q', 'text': 'Question'}],
                'queries': [{'id': 's', 'question_id': 'q', 'platform': 'github', 'query': 'sample'}]}
        with patch.object(p, '_search', return_value={'state': 'rate_limited', 'reason': 'upstream cooldown'}), patch.object(p, 'read', side_effect=AssertionError('read failed search')):
            result = p.run_research(plan)
        query = result['providers_status']['github']['queries']['s']
        self.assertEqual(query['state'], 'rate_limited')
        self.assertEqual(result['documents'], [])
        self.assertEqual(self.store.stats()['counts']['research:other:content_error'], 1)

    def test_feed_content_hash_detects_shownotes_changes(self):
        import podcast
        before = podcast.normalize_feed_entries([{'guid': 'g', 'title': 'Episode', 'description': 'Summary', 'content_encoded': '<p>Notes A</p>'}])[0]
        after = podcast.normalize_feed_entries([{'guid': 'g', 'title': 'Episode', 'description': 'Summary', 'content_encoded': '<p>Notes B</p>'}], previous_ids={before['id']: before['content_hash']})[0]
        self.assertEqual(before['id'], after['id'])
        self.assertTrue(after['is_updated'])

    def test_research_uses_resolved_identity_and_matches_quotes_only(self):
        url = fixtures.PUBLIC
        plan = {'schema_version': 1, 'questions': [{'id': 'q', 'text': 'What is quoted?'}],
                'urls': [url], 'budget': {'seconds': 2, 'requests': 1, 'pages': 1, 'chars': 1000},
                'claims': [{'id': 'c', 'text': 'Unrelated semantic assertion',
                            'evidence': [{'source_url': url, 'quote': 'Extracted body', 'relation': 'supports'}]}]}
        observations = []
        def fetched(*args, **kwargs):
            observations.append(p.remaining())
            return b'<head><link rel="canonical" href="https://other.example/fake"></head><main><p>Extracted body</p></main>', url, 'text/html'
        with patch.object(p, 'fetch', side_effect=fetched), patch.object(p, 'validate_url', side_effect=self.fake_validate):
            result = p.run_research(plan)
        self.assertLessEqual(observations[0], 2)
        self.assertEqual(result['documents'][0]['doc_id'], 'doc_' + hashlib.sha256(url.encode()).hexdigest()[:12])
        self.assertEqual(result['claims'][0]['status'], 'quote_matched')
        self.assertNotIn('supported', json.dumps(result['claims']))

    def test_podcast_and_rss_expose_episodes_without_audio_fetch(self):
        with patch.object(p, 'fetch', return_value=(FEED, fixtures.PUBLIC, 'application/rss+xml')) as fetch, patch.object(p, 'validate_url', side_effect=self.fake_validate):
            result = p.read_podcast(fixtures.PUBLIC)
            rss = p.read(fixtures.PUBLIC, kind='rss')
        self.assertEqual(fetch.call_count, 2)
        episode = result['episodes'][0]
        self.assertEqual(episode['rss_summary'], 'Summary')
        self.assertIsNone(episode['shownotes'])
        self.assertTrue(episode['audio']['unverified_reference'])
        self.assertEqual(rss['episodes'][0]['id'], episode['id'])

    def test_optional_shownotes_accepts_unverified_body_and_never_labels_transcript(self):
        with patch.object(p, 'fetch', return_value=(FEED, fixtures.PUBLIC, 'application/rss+xml')), patch.object(p, 'read', return_value={
            'state': 'fetched_unverified', 'url': 'https://example.com/episode', 'text': 'Notes body',
            'content_hash': 'abc', 'truncated': True}):
            result = p.read_podcast(fixtures.PUBLIC, shownotes=True)
        episode = result['episodes'][0]
        self.assertEqual(episode['shownotes_status'], 'fetched_unverified')
        self.assertEqual(episode['shownotes'], 'Notes body')
        self.assertTrue(episode['shownotes_partial'])
        self.assertNotEqual(episode.get('transcript'), episode['shownotes'])

    def test_podcast_cli_previous_validation_fails_before_network(self):
        with patch.object(p, 'fetch', side_effect=AssertionError('network')):
            with self.assertRaises(p.Failure):
                p.read_podcast(fixtures.PUBLIC, previous=[1])
            code, result = self.capture_main(['podcast', fixtures.PUBLIC, '--limit', '0'])
        self.assertEqual(code, 1)
        self.assertEqual(result['state'], 'rejected')
