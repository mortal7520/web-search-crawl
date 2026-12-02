"""Representation identity, scheduling, DOM provenance and deadline regressions."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import platforms as p
import browser
from state import State
import test_platforms as fixtures
PUBLIC = fixtures.PUBLIC


class CacheValidationTests(fixtures.Isolated):
    curl = fixtures.NetworkTests.curl

    def test_etag_304_preserves_original_time_and_body(self):
        clock = [1000.]
        self.store.clock = lambda: clock[0]
        body = b'<main><h1>Stable</h1><p>Original content</p></main>'
        callbacks = [self.curl(200, 'Content-Type: text/html\nETag: "a"\n', body), self.curl(304, 'ETag: "a"\n', b'')]
        commands = []
        def run(cmd, **kwargs):
            commands.append(cmd)
            return callbacks.pop(0)(cmd, **kwargs)
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'now', side_effect=lambda: p.dt.datetime.fromtimestamp(clock[0], p.dt.timezone.utc).isoformat()), patch.object(p.subprocess, 'run', side_effect=run):
            first = p.read(PUBLIC, cache_ttl=10)
            clock[0] += 11
            second = p.read(PUBLIC, cache_ttl=10)
            third = p.read(PUBLIC, cache_ttl=10)
        self.assertEqual(first['text'], second['text'])
        self.assertEqual(first['fetched_at'], second['fetched_at'])
        self.assertNotEqual(first['validated_at'], second['validated_at'])
        self.assertTrue(second['revalidated'])
        self.assertTrue(third['cache_hit'])
        self.assertEqual(len(commands), 2)
        self.assertIn('If-None-Match: "a"', commands[1])

    def test_state_retains_only_validators_and_no_store_discards(self):
        clock = [1000.]
        self.store.clock = lambda: clock[0]
        key = self.store.cache_key(PUBLIC, 'direct', 'auto')
        result = {'state': 'fetched_unverified', 'text': 'old', 'source': {'via': 'direct'},
                  'http': {'url': PUBLIC, 'etag': '"a"'}}
        self.store.put(key, result, 10)
        clock[0] += 11
        self.assertIsNone(self.store.get(key, 10))
        self.assertTrue(self.store.get(key, 10, True)['cache_stale'])
        result['http']['cache_control'] = 'no-store'
        self.assertFalse(self.store.put(key, result, 10)['cache_stored'])
        self.assertIsNone(self.store.get(key, 10, True))

    def test_vary_unknown_and_max_age_are_honored(self):
        key = self.store.cache_key(PUBLIC, 'direct', 'auto')
        result = {'state': 'read_ok', 'text': 'body', 'http': {'vary': 'Origin'}}
        self.assertFalse(self.store.put(key, result, 100)['cache_stored'])
        self.store.clock = lambda: 1000.
        result['http'] = {'cache_control': 'max-age=4'}
        info = self.store.put(key, result, 100)
        self.assertEqual(info['expires_at'], p.dt.datetime.fromtimestamp(1004, p.dt.timezone.utc).isoformat())

    def test_upstream_age_reduces_freshness_and_no_cache_keeps_only_validator(self):
        key = self.store.cache_key(PUBLIC, 'direct', 'auto')
        self.store.clock = lambda: 1000.
        result = {'state': 'read_ok', 'text': 'body', 'source': {'via': 'direct'},
                  'http': {'url': PUBLIC, 'etag': '"a"', 'cache_control': 'max-age=10',
                           'date': 'Thu, 01 Jan 1970 00:16:35 GMT', 'age': '8'}}
        info = self.store.put(key, result, 100)
        self.assertEqual(info['expires_at'], p.dt.datetime.fromtimestamp(1002, p.dt.timezone.utc).isoformat())
        result['http']['cache_control'] = 'no-cache'
        self.store.put(key, result, 100)
        self.assertIsNone(self.store.get(key, 100))
        self.assertTrue(self.store.get(key, 100, True)['cache_stale'])

    def test_last_modified_condition_and_conflicting_304_fail_without_replay(self):
        body = b'<main><p>Original content</p></main>'
        callbacks = [self.curl(200, 'Content-Type: text/html\nETag: "a"\nLast-Modified: Thu, 01 Jan 1970 00:00:00 GMT\nCache-Control: no-cache\n', body),
                     self.curl(304, 'ETag: "b"\n', b'')]
        commands = []
        def run(cmd, **kwargs):
            commands.append(cmd)
            return callbacks.pop(0)(cmd, **kwargs)
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=run):
            p.read(PUBLIC, cache_ttl=100)
            with self.assertRaises(p.Failure) as error:
                p.read(PUBLIC, cache_ttl=100)
        self.assertEqual(error.exception.state, 'content_error')
        self.assertEqual(len(commands), 2)
        self.assertIn('If-Modified-Since: Thu, 01 Jan 1970 00:00:00 GMT', commands[1])

    def test_identical_cached_reads_coalesce_and_locks_are_released(self):
        calls = []
        def read_once(*args):
            calls.append(args)
            time.sleep(.02)
            return {'state': 'fetched_unverified', 'text': 'One body', 'source': {'via': 'direct'}}
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, '_read_once', side_effect=read_once):
            result = p.batch([PUBLIC] * 4, cache_ttl=30)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['failed'], 0)
        self.assertEqual(p._READ_LOCKS, {})

    def test_host_limiter_bounds_real_fetches_and_output_order(self):
        active, peak = {}, {}
        lock = threading.Lock()
        callback = self.curl(200, 'Content-Type: text/plain\n', b'body')
        def run(cmd, **kwargs):
            host = p.urlsplit(cmd[-1]).hostname
            with lock:
                active[host] = active.get(host, 0) + 1
                peak[host] = max(peak.get(host, 0), active[host])
            time.sleep(.01)
            try:
                return callback(cmd, **kwargs)
            finally:
                with lock:
                    active[host] -= 1
        urls = ['https://example.com/' + str(i) for i in range(6)] + ['https://other.example/']
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=run):
            result = p.batch(urls, per_host=1)
        self.assertEqual([x['url'] for x in result['data']], urls)
        self.assertEqual(peak['example.com'], 1)
        self.assertEqual(peak['other.example'], 1)

    def test_format_offsets_and_partial_blocks_are_not_mixed(self):
        result = {'text': 'Heading\nabcdef', 'markdown': '# Heading\nabcdef',
                  'blocks': [{'id': 'b1', 'text': 'abcdef', 'char_start': 8, 'char_end': 14, 'table': {'rows': ['large']}}],
                  'sections': [{'id': 's1', 'char_start': 8, 'char_end': 14}]}
        page = p._page(result, 3, 1, 'blocks', 's1')
        self.assertEqual(page['text'], 'bcd')
        self.assertTrue(page['blocks'][0]['partial'])
        self.assertNotIn('table', page['blocks'][0])
        markdown = p._page(result, 4, 0, 'markdown')
        self.assertEqual(markdown['text'], '# He')
        self.assertNotIn('blocks', markdown)
        with self.assertRaises(p.Failure):
            p._page(result, 4, 0, 'markdown', 's1')

    def test_missing_filter_metadata_is_explained(self):
        diagnostics = {}
        rows = p.normalize_results([{'title': 'Article', 'url': PUBLIC}], 'web', after='2026-01-01', diagnostics=diagnostics)
        self.assertEqual(rows, [])
        self.assertEqual(diagnostics['excluded'], {'missing_date': 1})


class DOMTests(unittest.TestCase):
    def test_discovered_tools_capture_partial_and_close_without_unsafe_code(self):
        calls = []
        class Fake:
            def __init__(self, *args): pass
            def send(self, obj): pass
            def request(self, method, args):
                return {'tools': [{'name': 'browser_navigate'}, {'name': 'browser_evaluate'}]}
            def call(self, name, args):
                calls.append((name, args))
                if name == 'browser_evaluate':
                    return {'content': [{'type': 'text', 'text': '### Result\n' + json.dumps({'url': PUBLIC, 'html': '<main>Loaded</main>', 'ready': False, 'dom_truncated': False})}]}
                return {}
            def close(self): calls.append(('closed', {}))
        with tempfile.TemporaryDirectory() as tmp:
            command = Path(tmp) / 'bin/cap-browser-mcp'
            command.parent.mkdir()
            command.write_text('fixture')
            command.chmod(0o755)
            capture = browser.read_dom(PUBLIC, center=tmp, validate_url=lambda url: (url, '93.184.216.34'),
                                       deadline=time.monotonic() + 5, session_factory=Fake)
        self.assertEqual(capture['completeness'], 'partial')
        self.assertEqual(calls[-1][0], 'closed')
        self.assertEqual([name for name, _ in calls[:-1]], ['browser_navigate', 'browser_evaluate'])
        self.assertNotIn('browser_run_code_unsafe', repr(calls))

    def test_budget_and_invalid_scrolls_fail_before_start(self):
        with self.assertRaises(browser.BrowserError):
            browser.read_dom(PUBLIC, center='/', validate_url=lambda url: (url, ''), deadline=0, scrolls=9)


if __name__ == '__main__':
    unittest.main()
