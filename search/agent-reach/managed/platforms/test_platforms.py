"""Offline public-reader behavior tests; all remote/process work is injected."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import platforms as p
import media
from state import State, MAX_CACHE_FILES, MAX_LATENCY_MS

PUBLIC = 'https://example.com/'
ADDRESS = '93.184.216.34'


class Isolated(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = State(self.directory.name)
        self.state_patch = patch.object(p, 'STATE', self.store)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.addCleanup(self.directory.cleanup)

    def fake_validate(self, url, *, allow_configured_host=False, expected_origin=None):
        return p.public_url(url), ADDRESS

    def capture_main(self, args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = p.main(args)
        return code, json.loads(stream.getvalue())


class RoutingTests(Isolated):
    def test_route_is_local_and_host_matching_has_boundaries(self):
        with patch.object(p.socket, 'getaddrinfo', side_effect=AssertionError('DNS')), patch.object(p, 'fetch', side_effect=AssertionError('fetch')), patch.object(p, 'run_command', side_effect=AssertionError('process')):
            self.assertEqual(p.route('https://www.youtube.com/watch?v=x')['platform'], 'youtube')
            self.assertEqual(p.route('https://youtube.com.evil.example/watch')['platform'], 'web')
            self.assertEqual(p.route('https://m.weibo.cn/detail/42')['platform'], 'weibo')
            self.assertEqual(p.route('https://x.com/name/status/1')['preferred'], 'browser')
            self.assertFalse(p.route(PUBLIC)['network_checked'])

    def test_local_route_rejects_credentials_and_literal_private(self):
        for url in ('https://a:b@example.com', 'http://127.0.0.1', 'https://example.com/?access_token=x', 'https://example.com/?x-amz-signature=x', 'https://example.com:8080'):
            with self.subTest(url=url), self.assertRaises(p.Failure):
                p.route(url)

    def test_doctor_local_separates_presence_and_probe_without_network(self):
        with patch.object(p, 'probe', side_effect=AssertionError('probe')), patch.object(p.socket, 'getaddrinfo', side_effect=AssertionError('DNS')), patch.object(p.shutil, 'which', return_value='/local/fake'):
            result = p.doctor(only='github,x,exa')
        for row in result['channels']:
            self.assertEqual(row['state'], 'not_tested')
            self.assertEqual(row['installed']['state'], 'installed')
            self.assertEqual(row['probe']['state'], 'not_tested')
            self.assertIsNone(row['probe']['checked_at'])
            self.assertIn('scope', row['capability'])

    def test_live_requires_selection_and_never_turns_homepage_into_social_probe(self):
        with self.assertRaises(p.Failure):
            p.doctor(live=True)
        with patch.object(p, 'read', side_effect=AssertionError('unexpected fetch')):
            result = p.doctor(live=True, only='x,facebook,instagram')
        self.assertTrue(all(x['state'] == 'not_tested' for x in result['channels']))

    def test_registry_splits_social_and_papers_reviewed_host(self):
        ids = {e['id'] for e in p.entries()}
        self.assertNotIn('social-other', ids)
        self.assertTrue({'x', 'weibo', 'douyin', 'facebook', 'instagram', 'xueqiu', 'boss', 'papers'} <= ids)
        self.assertEqual(p.route('https://api.crossref.org/works')['platform'], 'papers')


class OperationTests(Isolated):
    def test_nested_short_budget_tightens_long_budget_cannot_refresh_and_exit_restores(self):
        clock = [100.0]
        with patch.object(p.time, 'monotonic', side_effect=lambda: clock[0]):
            with p.operation(60):
                self.assertEqual(p._DEADLINE.get(), 160.0)
                clock[0] = 110.0
                with p.operation(5):
                    self.assertEqual(p._DEADLINE.get(), 115.0)
                    clock[0] = 112.0
                    with p.operation(90):
                        self.assertEqual(p._DEADLINE.get(), 115.0)
                        self.assertEqual(p.remaining(), 3.0)
                    self.assertEqual(p._DEADLINE.get(), 115.0)
                self.assertEqual(p._DEADLINE.get(), 160.0)
                clock[0] = 116.0
                self.assertEqual(p.remaining(), 44.0)
            self.assertIsNone(p._DEADLINE.get())

    def test_exception_restores_outer_budget_and_expired_outer_budget_cannot_restart(self):
        clock = [100.0]
        with patch.object(p.time, 'monotonic', side_effect=lambda: clock[0]):
            with p.operation(30):
                clock[0] = 105.0
                with self.assertRaises(p.Failure) as error:
                    with p.operation(5):
                        clock[0] = 111.0
                        p.remaining()
                self.assertEqual(error.exception.state, 'timeout')
                self.assertEqual(p._DEADLINE.get(), 130.0)
                self.assertEqual(p.remaining(), 19.0)
                with self.assertRaisesRegex(RuntimeError, 'fixture'):
                    with p.operation(1):
                        raise RuntimeError('fixture')
                self.assertEqual(p._DEADLINE.get(), 130.0)
                clock[0] = 131.0
                with p.operation(60):
                    self.assertEqual(p._DEADLINE.get(), 130.0)
                    with self.assertRaises(p.Failure) as error:
                        p.remaining()
                    self.assertEqual(error.exception.state, 'timeout')
                self.assertEqual(p._DEADLINE.get(), 130.0)
            self.assertIsNone(p._DEADLINE.get())


class NetworkTests(Isolated):
    def curl(self, response_code=200, headers='Content-Type: text/html\n', body=b'<p>ok</p>'):
        def fake(cmd, **kwargs):
            Path(cmd[cmd.index('--dump-header') + 1]).write_text('HTTP/1.1 fixture\n' + headers)
            Path(cmd[cmd.index('--output') + 1]).write_bytes(body)
            return SimpleNamespace(returncode=0, stdout=str(response_code))
        return fake

    def test_redirects_share_one_total_budget(self):
        observed = []
        elapsed = [0.0]
        def curl(cmd, **kwargs):
            observed.append((float(cmd[cmd.index('--max-time') + 1]), kwargs['timeout']))
            elapsed[0] += 8
            return self.curl(302, 'Location: /next\n')(cmd, **kwargs)
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.time, 'monotonic', side_effect=lambda: elapsed[0]), patch.object(p.subprocess, 'run', side_effect=curl):
            with self.assertRaises(p.Failure) as error:
                p.fetch(PUBLIC)
        self.assertEqual(error.exception.state, 'timeout')
        self.assertEqual(len(observed), 4)
        self.assertGreater(observed[0][0], observed[-1][0])
        self.assertLessEqual(observed[0][1], 30)

    def test_rate_limit_records_cooldown_without_retry(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=self.curl(429, 'Retry-After: 60\n')) as run:
            with self.assertRaises(p.Failure) as error:
                p.fetch('https://api.github.com/search/repositories?q=private-fixture')
            self.assertEqual(error.exception.state, 'rate_limited')
            with self.assertRaises(p.Failure) as error:
                p.fetch('https://api.github.com/search/repositories?q=other')
            self.assertEqual(error.exception.state, 'cooldown')
            self.assertEqual(run.call_count, 1)
        saved = (Path(self.directory.name) / 'metrics.json').read_text()
        self.assertNotIn('private-fixture', saved)
        self.assertNotIn('api.github.com', saved)

    def test_github_403_exhausted_quota_is_rate_limited(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=self.curl(403, 'X-RateLimit-Remaining: 0\n')):
            with self.assertRaises(p.Failure) as error:
                p.fetch('https://api.github.com/search/repositories?q=test')
        self.assertEqual(error.exception.state, 'rate_limited')

    def test_timeout_and_large_response_are_typed(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=subprocess.TimeoutExpired('curl', 1)):
            with self.assertRaises(p.Failure) as error:
                p.fetch(PUBLIC)
        self.assertEqual(error.exception.state, 'timeout')
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=self.curl(body=b'x' * (p.MAX_BYTES + 1))):
            with self.assertRaises(p.Failure) as error:
                p.fetch(PUBLIC)
        self.assertEqual(error.exception.state, 'content_error')

    def test_curl_does_not_use_config_cookies_or_proxy(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p.subprocess, 'run', side_effect=self.curl()) as run:
            p.fetch(PUBLIC)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[1], '--disable')
        self.assertIn('--resolve', cmd)
        self.assertEqual(cmd[cmd.index('--noproxy') + 1], '*')
        self.assertNotIn('--location', cmd)
        self.assertNotIn('--cookie', cmd)

    def test_network_policy_grants_and_revocations_take_effect_on_next_validation(self):
        policy = Path(self.directory.name) / 'network.json'
        fake_dns = [(0, 0, 0, '', ('198.18.0.5', 443))]
        with patch.object(p, 'HERE', Path(self.directory.name)), patch.object(p.socket, 'getaddrinfo', return_value=fake_dns):
            policy.write_text(json.dumps({'fake_ip_public_hosts': []}))
            with self.assertRaises(p.Failure) as error:
                p.validate_url(PUBLIC)
            self.assertEqual(error.exception.state, 'network_policy_rejected')
            policy.write_text(json.dumps({'fake_ip_public_hosts': ['example.com']}))
            self.assertEqual(p.validate_url(PUBLIC), (PUBLIC, '198.18.0.5'))
            policy.write_text(json.dumps({'fake_ip_public_hosts': []}))
            with self.assertRaises(p.Failure) as error:
                p.validate_url(PUBLIC)
            self.assertEqual(error.exception.state, 'network_policy_rejected')

    def test_process_capture_is_bounded_and_deadline_kills_slow_process(self):
        with p.operation(2):
            with self.assertRaises(p.Failure) as error:
                p.run_command([sys.executable, '-c', 'import sys; sys.stdout.write("x" * 2200000)'])
        self.assertEqual(error.exception.state, 'content_error')
        with p.operation(.15):
            with self.assertRaises(p.Failure) as error:
                p.run_command([sys.executable, '-c', 'import time; time.sleep(2)'])
        self.assertEqual(error.exception.state, 'timeout')


class ReadTests(Isolated):
    def test_short_valid_page_is_preserved_and_long_body_paginated(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(b'<article><h1>Hello</h1><p>Short valid content.</p></article>', PUBLIC, 'text/html')):
            result = p.read(PUBLIC)
        self.assertEqual(result['state'], 'fetched_unverified')
        self.assertIn('Short valid content.', result['text'])
        self.assertIn('extraction', result)
        body = 'A' * 20 + 'B' * 10
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body.encode(), PUBLIC, 'text/plain')):
            first = p.read(PUBLIC, max_chars=20)
            second = p.read(PUBLIC, max_chars=20, offset=20)
        self.assertEqual(first['text'], 'A' * 20)
        self.assertEqual(first['next_offset'], 20)
        self.assertEqual(second['text'], 'B' * 10)
        self.assertEqual(second['total_chars'], 30)
        self.assertIsNone(second['next_offset'])

    def test_xhtml_not_misclassified_as_feed(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(b'<html><body><article>Actual XHTML article.</article></body></html>', PUBLIC, 'application/xhtml+xml')):
            self.assertIn('Actual XHTML', p.read(PUBLIC)['text'])

    def test_javascript_and_login_shell_rejected_but_article_discussion_allowed(self):
        for body, state in [(b'<title>Login</title><p>Sign in to continue</p>', 'blocked'), (b'<title>App</title><p>Please enable JavaScript to continue</p>', 'content_error')]:
            with self.subTest(body=body), patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body, PUBLIC, 'text/html')):
                with self.assertRaises(p.Failure) as error:
                    p.read(PUBLIC)
                self.assertEqual(error.exception.state, state)
        body = '<title>Authentication guide</title><article>Applications display sign in to continue. ' + ('Valid article prose. ' * 100) + '</article>'
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body.encode(), PUBLIC, 'text/html')):
            self.assertEqual(p.read(PUBLIC)['state'], 'fetched_unverified')

    def test_short_security_and_captcha_articles_are_not_keyword_blocked(self):
        articles = [
            '<title>Security verification</title><article><h1>Security verification</h1><p>CAPTCHA checks can reduce automated abuse. This article explains their limitations.</p></article>',
            '<title>CAPTCHA</title><article><h1>CAPTCHA</h1><p>The prompt "Verify you are human" is often a security verification step.</p></article>',
            '<title>Access denied: a debugging guide</title><article><p>Sign in to continue is a message that applications show when sessions expire.</p></article>',
            '<title>Please enable JavaScript</title><article><p>This article discusses why the message please enable JavaScript is shown by applications.</p></article>',
            '<meta property="og:title" content="Access denied"><article><p>These short notes explain HTTP permissions and error handling.</p></article>',
        ]
        for body in articles:
            with self.subTest(body=body), patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body.encode(), PUBLIC, 'text/html')):
                result = p.read(PUBLIC)
                self.assertEqual(result['state'], 'fetched_unverified')
                self.assertLess(result['total_chars'], 1200)
        document = b'Title: Security verification\nURL Source: https://example.com/\nMarkdown Content:\nCAPTCHA is a security verification technique. This short article explains its limitations.'
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(document, 'https://r.jina.ai/' + PUBLIC, 'text/plain')):
            self.assertEqual(p.read(PUBLIC, via='jina')['state'], 'fetched_unverified')

    def test_actual_challenge_controls_and_instruction_shells_are_blocked(self):
        shells = [
            '<title>Just a moment</title><p>' + 'Verify you are human. ' * 20 + '</p>',
            '<title>Public site</title><form id="challenge-form"></form><p>Please complete the CAPTCHA to continue.</p>',
            '<title>Sign in</title><form><input type="password"></form>',
            '<title>Public site</title><script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script>',
            '<title>Public site</title><iframe src="https://challenges.cloudflare.com/turnstile/v0/test"></iframe><p>Verify you are human.</p>',
        ]
        for body in shells:
            with self.subTest(body=body), patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body.encode(), PUBLIC, 'text/html')):
                with self.assertRaises(p.Failure) as error:
                    p.read(PUBLIC)
                self.assertEqual(error.exception.state, 'blocked')
                self.assertTrue(error.exception.details['shell_evidence'])

    def test_captcha_widget_or_embedded_example_does_not_replace_article_evidence(self):
        body = '<title>Security verification</title><article><p>This short guide explains the accessibility costs of CAPTCHA challenges and the available alternatives.</p><form><div class="g-recaptcha"></div></form></article>'
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body.encode(), PUBLIC, 'text/html')):
            self.assertEqual(p.read(PUBLIC)['state'], 'fetched_unverified')
        # Code examples contain inert markup, even if it resembles a challenge.
        p._reject_shell({'title': 'Example markup', 'text': 'Verify you are human.'},
                        '<pre><code><form id="challenge-form"><input type="password"></form></code></pre>')

    def test_default_cli_read_never_adds_third_party_fallback(self):
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, '_read_once', side_effect=p.Failure('blocked', 'fixture')) as read:
            code, result = self.capture_main(['read', PUBLIC])
        self.assertEqual(code, 1)
        self.assertEqual(result['state'], 'blocked')
        self.assertEqual([call.args[1] for call in read.call_args_list], ['direct'])
        with patch.object(p, 'read', return_value={'state': 'fetched_unverified'}) as read:
            self.capture_main(['read', PUBLIC, '--via', 'auto'])
        self.assertEqual(read.call_args.args[1], 'auto')

    def test_auto_uses_suitable_fallback_once(self):
        result = {'state': 'fetched_unverified', 'text': 'Fallback public article', 'source': {'via': 'jina'}}
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, '_read_once', side_effect=[p.Failure('blocked', 'fixture'), result]) as read:
            response = p.read(PUBLIC, via='auto')
        self.assertEqual([call.args[1] for call in read.call_args_list], ['direct', 'jina'])
        self.assertEqual(response['attempts'][0]['state'], 'blocked')
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, '_read_once', side_effect=p.Failure('blocked', 'fixture')) as read:
            with self.assertRaises(p.Failure):
                p.read('https://x.com/public/status/1', via='auto')
        self.assertEqual(read.call_count, 1)

    def test_jina_source_mismatch_and_error_envelopes_rejected(self):
        for body in (b'Title: Wrong\nURL Source: https://other.example/\nMarkdown Content:\nWrong cached article.', b'Error: quota exceeded'):
            with self.subTest(body=body), patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body, 'https://r.jina.ai/' + PUBLIC, 'text/plain')):
                with self.assertRaises(p.Failure) as error:
                    p.read(PUBLIC, via='jina')
                self.assertEqual(error.exception.state, 'content_error')

    def test_jina_stats_use_actual_provider_for_auto_fallback_cache_and_failure(self):
        result = {'state': 'fetched_unverified', 'text': 'Fallback article', 'source': {'via': 'jina'}}
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, '_read_once', side_effect=[p.Failure('blocked', 'fixture'), result]) as read:
            p.read(PUBLIC, via='auto', cache_ttl=60)
            cached = p.read(PUBLIC, via='auto', cache_ttl=60)
        self.assertTrue(cached['cache_hit'])
        self.assertEqual(read.call_count, 2)
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, '_read_once', side_effect=p.Failure('content_error', 'fixture')):
            with self.assertRaises(p.Failure):
                p.read(PUBLIC, via='jina')
        stats = self.store.stats()
        self.assertEqual(stats['counts']['read:jina:fetched_unverified'], 2)
        self.assertEqual(stats['latency']['read:jina:fetched_unverified']['samples'], 2)
        self.assertEqual(stats['counts']['read:jina:content_error'], 1)
        self.assertNotIn('read:web:fetched_unverified', stats['counts'])

    def test_cache_opt_in_metadata_expiry_and_dns_before_hit(self):
        body = b'A private-to-local fixture body'
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(body, PUBLIC, 'text/plain')) as fetch:
            p.read(PUBLIC)
            self.assertFalse((Path(self.directory.name) / 'cache').exists())
            first = p.read(PUBLIC, cache_ttl=60, max_chars=5)
            second = p.read(PUBLIC, cache_ttl=60, offset=5, max_chars=100)
        self.assertEqual(fetch.call_count, 2)
        self.assertFalse(first['cache_hit'])
        self.assertTrue(second['cache_hit'])
        self.assertEqual(second['text'], body.decode()[5:])
        self.assertTrue(second['fetched_at'])
        self.assertTrue(second['expires_at'])
        with patch.object(p, 'validate_url', side_effect=p.Failure('network_policy_rejected', 'DNS changed')), patch.object(p, 'fetch', side_effect=AssertionError('cache bypass')):
            with self.assertRaises(p.Failure) as error:
                p.read(PUBLIC, cache_ttl=60)
        self.assertEqual(error.exception.state, 'network_policy_rejected')
        saved = (Path(self.directory.name) / 'metrics.json').read_text()
        self.assertNotIn('example.com', saved)
        self.assertNotIn(body.decode(), saved)

    def test_feed_and_generic_json_remain_compatible(self):
        feed = b'<rss version="2.0"><channel><title>Public feed</title><item><title>Story</title><link>https://example.com/story</link></item></channel></rss>'
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(feed, PUBLIC, 'application/rss+xml')):
            self.assertEqual(p.read(PUBLIC)['data'][0]['title'], 'Story')
        with patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', return_value=(b'{"code":200,"data":[1]}', PUBLIC, 'application/json')):
            self.assertEqual(p.read(PUBLIC)['data']['code'], 200)


class SearchTests(Isolated):
    def setUp(self):
        super().setUp()
        self.schema_patch = patch.multiple(p, _EXA_SCHEMA=None, _EXA_FAILURE=None)
        self.schema_patch.start()
        self.addCleanup(self.schema_patch.stop)

    def test_github_query_filters_pagination_and_legacy_fields(self):
        response = {'state': 'read_ok', 'url': 'https://api.github.com/search/repositories', 'data': {'items': [
            {'full_name': 'owner/repo', 'html_url': 'https://github.com/owner/repo', 'description': 'Public repo', 'language': 'Python', 'created_at': '2026-02-02T00:00:00Z', 'updated_at': '2026-08-01T00:00:00Z'}], 'incomplete_results': False}}
        with patch.object(p, 'json_read', return_value=response) as read:
            result = p.search('github', 'fixture', after='2026-01-01', before='2026-03-01', language='Python', limit=10, page=2, site='github.com', official=True)
        query = parse_qs(urlsplit(read.call_args.args[0]).query)
        self.assertEqual(query['per_page'], ['10'])
        self.assertEqual(query['page'], ['2'])
        self.assertIn('created:>=2026-01-01', query['q'][0])
        self.assertIn('language:Python', query['q'][0])
        self.assertEqual(result['data'][0]['full_name'], 'owner/repo')
        self.assertEqual(result['data'][0]['url'], 'https://github.com/owner/repo')
        self.assertEqual(result['data'][0]['official'], 'site-constrained-unverified')

    def test_crossref_filters_and_doi_dedup(self):
        payload = {'status': 'ok', 'message': {'total-results': 2, 'items': [
            {'title': ['<i>Public</i> paper'], 'DOI': '10.1000/XYZ', 'published': {'date-parts': [[2026, 1, 2]]}, 'language': 'en', 'publisher': 'Publisher'},
            {'title': ['Duplicate'], 'DOI': '10.1000/xyz', 'URL': 'https://doi.org/10.1000/xyz', 'published': {'date-parts': [[2026, 1, 2]]}, 'language': 'en'}]}}
        with patch.object(p, 'json_read', return_value={'data': payload, 'url': 'https://api.crossref.org/works'}) as read:
            result = p.search('papers', 'fixture query', after='2026-01-01', language='en', page=3, limit=5)
        query = parse_qs(urlsplit(read.call_args.args[0]).query)
        self.assertEqual(query['filter'], ['from-pub-date:2026-01-01'])
        self.assertEqual(query['offset'], ['10'])
        self.assertEqual(len(result['data']), 1)
        self.assertEqual(result['data'][0]['title'], 'Public paper')
        self.assertEqual(result['data'][0]['published'], '2026-01-02')
        self.assertEqual(result['data'][0]['published_precision'], 'day')
        self.assertIn('doi.org', result['data'][0]['url'])

    def test_crossref_year_month_and_day_precision_and_leap_bounds_are_preserved(self):
        for parts, published, precision, first, last in [
            ([2024], '2024', 'year', '2024-01-01', '2024-12-31'),
            ([2024, 5], '2024-05', 'month', '2024-05-01', '2024-05-31'),
            ([2024, 2], '2024-02', 'month', '2024-02-01', '2024-02-29'),
            ([2023, 2], '2023-02', 'month', '2023-02-01', '2023-02-28'),
            ([2024, 2, 29], '2024-02-29', 'day', '2024-02-29', '2024-02-29'),
        ]:
            item = {'title': ['Fixture paper'], 'DOI': '10.1000/precision', 'published': {'date-parts': [list(parts)]}}
            payload = {'status': 'ok', 'message': {'items': [item]}}
            with self.subTest(parts=parts), patch.object(p, 'json_read', return_value={'data': payload, 'url': 'https://api.crossref.org/works'}):
                result = p.search('papers', 'fixture')
            row = result['data'][0]
            self.assertEqual(row['published'], published)
            self.assertEqual(row['published_precision'], precision)
            self.assertEqual(row['published_date_parts'], parts)
            self.assertEqual(row['published_source'], 'published')
            self.assertEqual(row['published_range'], {'start': first, 'end': last})
            self.assertEqual(item['published'], {'date-parts': [parts]})

    def test_crossref_partial_date_filters_require_the_whole_interval_to_fit(self):
        cases = [
            ([2024], {'after': '2024-01-01', 'before': '2024-12-31'}, True),
            ([2024], {'after': '2024-01-02'}, False),
            ([2024], {'before': '2024-12-30'}, False),
            ([2024], {'after': '2023-12-31'}, True),
            ([2024], {'before': '2025-01-01'}, True),
            ([2024, 2], {'after': '2024-02-01', 'before': '2024-02-29'}, True),
            ([2024, 2], {'after': '2024-02-02'}, False),
            ([2024, 2], {'before': '2024-02-28'}, False),
            ([2023, 2], {'before': '2023-02-28'}, True),
            ([2023, 2], {'before': '2023-02-27'}, False),
            ([2024, 5, 12], {'after': '2024-05-12', 'before': '2024-05-12'}, True),
            ([2024, 5, 12], {'after': '2024-05-13'}, False),
            ([2024, 5, 12], {'before': '2024-05-11'}, False),
        ]
        for parts, options, accepted in cases:
            item = {'title': ['Fixture paper'], 'DOI': '10.1000/bounds', 'published': {'date-parts': [parts]}}
            payload = {'status': 'ok', 'message': {'items': [item]}}
            with self.subTest(parts=parts, options=options), patch.object(p, 'json_read', return_value={'data': payload, 'url': 'https://api.crossref.org/works'}):
                result = p.search('papers', 'fixture', **options)
            self.assertEqual(result['returned'], int(accepted))
            self.assertIn('entire possible publication interval', result['source']['date_semantics'])
            if accepted:
                self.assertEqual(result['data'][0]['published_date_parts'], parts)

    def test_crossref_unknown_or_invalid_dates_stay_unknown_and_cannot_pass_date_filter(self):
        for vectors in (None, [], [2024], [[]], [[0]], [[10000]], [[2024, 0]], [[2024, 13]],
                        [[2024, 1, 0]], [[2023, 2, 29]], [[2024, 1, 1, 5]], [[True]], [[2024, '5']],
                        [[2024.0]], [[2024], [2025]], '2024'):
            item = {'title': ['Unknown date'], 'DOI': '10.1000/unknown', 'published': {'date-parts': vectors}}
            payload = {'status': 'ok', 'message': {'items': [item]}}
            with self.subTest(vectors=vectors), patch.object(p, 'json_read', return_value={'data': payload, 'url': 'https://api.crossref.org/works'}):
                row = p.search('papers', 'fixture')['data'][0]
                self.assertIsNone(row['published'])
                self.assertEqual(row['published_precision'], 'unknown')
                self.assertIsNone(row['published_range'])
                self.assertIsNone(row['published_date_parts'])
                self.assertEqual(p.search('papers', 'fixture', after='2024-01-01')['returned'], 0)
                self.assertEqual(p.search('papers', 'fixture', before='2024-12-31')['returned'], 0)

    def test_crossref_date_source_is_explicit_without_upgrading_primary_precision(self):
        for fields, published, source in [
            ({'published': {'date-parts': [[2024]]}, 'published-online': {'date-parts': [[2024, 5, 12]]}}, '2024', 'published'),
            ({'published': {'date-parts': []}, 'published-print': {'date-parts': [[2024, 5]]}}, '2024-05', 'published-print'),
            ({'published-online': {'date-parts': [[2024, 6]]}}, '2024-06', 'published-online'),
            ({'issued': {'date-parts': [[2024, 7, 8]]}}, '2024-07-08', 'issued'),
        ]:
            item = {'title': ['Source date'], 'DOI': '10.1000/source', **fields}
            payload = {'status': 'ok', 'message': {'items': [item]}}
            with self.subTest(fields=fields), patch.object(p, 'json_read', return_value={'data': payload, 'url': 'https://api.crossref.org/works'}):
                row = p.search('papers', 'fixture')['data'][0]
            self.assertEqual(row['published'], published)
            self.assertEqual(row['published_source'], source)

    def test_bilibili_filters_strip_markup_keep_bvid(self):
        records = [{'title':'<em>Video</em> &amp; Python', 'bvid':'BVfixture', 'pubdate':1767225600, 'description':'Summary'}]
        payload = {'code':0, 'data':{'result':[{'result_type':'video','data':records}]}}
        with patch.object(p, 'json_read', return_value={'data':payload, 'url':'https://api.bilibili.com/search'}):
            result = p.search('bilibili', 'Python')
        self.assertEqual(result['data'][0]['title'], 'Video & Python')
        self.assertEqual(result['data'][0]['bvid'], 'BVfixture')
        self.assertIn('/video/BVfixture', result['data'][0]['url'])

    def test_exact_site_missing_metadata_and_tracking_dedup(self):
        raw = [
            {'title':'One', 'url':'https://www.python.org/doc/?utm_source=x', 'published':'2026-02-01', 'language':'en'},
            {'title':'Duplicate', 'url':'http://python.org/doc#section', 'published':'2026-02-01', 'language':'en'},
            {'title':'Lookalike', 'url':'https://python.org.evil.example/doc', 'published':'2026-02-01', 'language':'en'},
            {'title':'Missing date', 'url':'https://python.org/missing', 'language':'en'},
            {'title':'Private', 'url':'http://127.0.0.1/'},
            {'title':'Signed', 'url':'https://python.org/signed?token=secret'},
        ]
        result = p.normalize_results(raw, 'web', site='python.org', after='2026-01-01', language='en')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], 'One')

    def test_official_needs_explicit_source_and_invalid_filters_never_fetch(self):
        for options in ({'official':True}, {'after':'yesterday'}, {'after':'2026-01-01', 'before':'2025-01-01'}, {'limit':51}, {'page':0}):
            with self.subTest(options=options), patch.object(p, 'json_read', side_effect=AssertionError('fetch')), self.assertRaises(p.Failure):
                p.search('github', 'query', **options)

    def test_exa_schema_discovered_once_and_actual_properties_used(self):
        schema = {'tools':[{'name':'web_search_exa', 'inputSchema':{'properties':{'query':{}, 'numResults':{'maximum':100}, 'objective':{}}, 'required':['query']}}]}
        result = {'results':[{'title':'Actual result','url':'https://example.com/result','publishedDate':'2026-02-01','language':'en'}]}
        calls = []
        def run(cmd):
            calls.append(cmd)
            return 0, json.dumps(schema if cmd[1] == 'list' else result), ''
        with patch.object(p.shutil, 'which', return_value='/local/mcporter'), patch.object(p, 'run_command', side_effect=run):
            for _ in range(2):
                output = p.search('web', 'fixture query', site='example.com', after='2026-01-01', language='en', limit=3)
        self.assertEqual(sum(cmd[1] == 'list' for cmd in calls), 1)
        self.assertEqual(len(output['data']), 1)
        args = json.loads(calls[1][calls[1].index('--args') + 1])
        self.assertEqual(args['numResults'], 3)
        self.assertIn('site:example.com', args['query'])
        self.assertIn('--no-oauth', calls[0])
        self.assertIn('--no-oauth', calls[1])

    def test_web_prefix_over_limit_is_rejected_before_schema_discovery_or_process(self):
        with patch.object(p, 'exa_schema', side_effect=AssertionError('schema')), patch.object(p, 'run_command', side_effect=AssertionError('process')):
            with self.assertRaises(p.Failure) as error:
                p.web_search('fixture', site=None, after=None, before=None, language=None, limit=50, page=3, official=False)
            self.assertEqual(error.exception.state, 'rejected')
            code, result = self.capture_main(['search', 'web', 'fixture', '--limit', '50', '--page', '3'])
        self.assertEqual(code, 1)
        self.assertEqual(result['state'], 'rejected')
        self.assertIsNone(p._EXA_SCHEMA)
        self.assertIsNone(p._EXA_FAILURE)

    def test_web_prefix_limit_boundary_still_requests_100_records(self):
        schema = {'tools': [{'name': 'web_search_exa', 'inputSchema': {'properties': {'query': {}, 'numResults': {'maximum': 100}}, 'required': ['query']}}]}
        with patch.object(p.shutil, 'which', return_value='/local/mcporter'), patch.object(p, 'run_command', side_effect=[(0, json.dumps(schema), ''), (0, json.dumps({'results': []}), '')]) as run:
            _, source = p.web_search('fixture', site=None, after=None, before=None, language=None, limit=50, page=2, official=False)
        self.assertEqual(source['requested_records'], 100)
        args = json.loads(run.call_args.args[0][run.call_args.args[0].index('--args') + 1])
        self.assertEqual(args['numResults'], 100)

    def test_tool_errors_not_results_and_rate_limit_never_retried(self):
        schema = {'tools':[{'name':'web_search_exa', 'inputSchema':{'properties':{'query':{}}, 'required':['query']}}]}
        payload = {'isError':True,'content':[{'type':'text','text':'429 quota exceeded URL: https://example.com'}]}
        with patch.object(p.shutil, 'which', return_value='/local/mcporter'), patch.object(p, 'run_command', side_effect=[(0,json.dumps(schema),''), (0,json.dumps(payload),'')]) as run:
            with self.assertRaises(p.Failure) as error:
                p.web_search('fixture query', site=None, after=None, before=None, language=None, limit=5, page=1, official=False)
            self.assertEqual(error.exception.state,'rate_limited')
            with self.assertRaises(p.Failure) as error:
                p.web_search('second query', site=None, after=None, before=None, language=None, limit=5, page=1, official=False)
            self.assertEqual(error.exception.state,'cooldown')
            self.assertEqual(run.call_count,2)
        for bad in ({'error':'failed','results':[{'title':'Fake','url':PUBLIC}]}, {'structuredContent':{'error':'denied','results':[]}}, {'content':[{'type':'text','text':'Error: failed URL: https://example.com'}]}):
            with self.subTest(bad=bad), self.assertRaises(p.Failure):
                p.exa_records(bad)

    def test_exa_schema_failures_cached_and_text_records_recognized(self):
        with patch.object(p.shutil, 'which', return_value='/local/mcporter'), patch.object(p, 'run_command', return_value=(0,json.dumps({'tools':[]}),'')) as run:
            for _ in range(2):
                with self.assertRaises(p.Failure):
                    p.exa_schema()
            self.assertEqual(run.call_count,1)
        result = p.exa_records({'content':[{'type':'text','text':'Title: Public article\nURL: https://example.com/story\nPublished Date: 2026-01-02\nText: Actual snippet'}]})
        self.assertEqual(result[0]['title'],'Public article')
        self.assertEqual(result[0]['published'],'2026-01-02')


class StateAndBatchTests(Isolated):
    def test_cache_expiry_cardinality_permissions_and_clear(self):
        clock = [1000.0]
        store = State(self.directory.name, clock=lambda:clock[0])
        for index in range(MAX_CACHE_FILES + 3):
            store.put(store.cache_key(str(index),'direct','auto'), {'state':'fetched_unverified','text':'fixture'}, 60)
        self.assertEqual(store.stats()['cache']['entries'], MAX_CACHE_FILES)
        files = list((Path(self.directory.name) / 'cache').iterdir())
        if os.name == 'posix':
            self.assertTrue(all(x.stat().st_mode & 0o777 == 0o600 for x in files))
        key = store.cache_key('32','direct','auto')
        self.assertIsNotNone(store.get(key,60))
        clock[0] += 61
        self.assertIsNone(store.get(key,60))
        self.assertEqual(store.stats()['cache']['entries'],0)
        store.put(key,{'state':'read_ok','data':[1]},60)
        self.assertEqual(store.clear()['removed_entries'],1)

    def test_metrics_sanitize_dimensions_and_concurrent_updates(self):
        threads = [threading.Thread(target=lambda:self.store.record('read','web','read_ok', .125)) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.store.record('secret query','https://example.com/secret','raw page body', .25)
        stats = self.store.stats()
        self.assertEqual(stats['counts']['read:web:read_ok'],20)
        self.assertEqual(stats['latency']['read:web:read_ok'],
                         {'samples': 20, 'total_ms': 2500, 'min_ms': 125, 'max_ms': 125, 'mean_ms': 125.0})
        self.assertIn('read:other:error', stats['latency'])
        saved = (Path(self.directory.name) / 'metrics.json').read_text()
        self.assertNotIn('secret',saved)
        self.assertNotIn('example.com',saved)
        self.assertNotIn('raw page body',saved)

    def test_latency_is_bounded_aggregate_and_invalid_values_are_not_persisted(self):
        for value in (.1, .3, 10000, float('nan'), float('inf'), -1, 'secret timing', True):
            self.store.record('video', 'youtube', 'captions', value)
        stats = self.store.stats()
        values = stats['latency']['video:youtube:captions']
        self.assertEqual(stats['counts']['video:youtube:captions'], 8)
        self.assertEqual(values['samples'], 3)
        self.assertEqual(values['total_ms'], MAX_LATENCY_MS + 400)
        self.assertEqual(values['min_ms'], 100)
        self.assertEqual(values['max_ms'], MAX_LATENCY_MS)
        self.assertAlmostEqual(values['mean_ms'], (MAX_LATENCY_MS + 400) / 3, places=2)
        saved = (Path(self.directory.name) / 'metrics.json').read_text()
        self.assertNotIn('secret', saved)
        self.assertNotIn('NaN', saved)
        self.assertNotIn('Infinity', saved)
        self.assertNotIn('mean_ms', saved)

    def test_old_metrics_migrate_and_untrusted_latency_dimensions_are_removed(self):
        path = Path(self.directory.name) / 'metrics.json'
        path.write_text(json.dumps({'counts': {'read:web:read_ok': 2}, 'cooldowns': {}}))
        self.assertEqual(self.store.stats()['latency'], {})
        self.store.record('read', 'web', 'read_ok', .1)
        old = json.loads(path.read_text())
        old['latency']['secret:https://private.example:body'] = {'samples': 1, 'total_ms': 10, 'min_ms': 10, 'max_ms': 10}
        old['latency']['read:web:read_ok']['raw_query'] = 'private fixture'
        old['latency']['read:web:error'] = {'samples': 1, 'total_ms': 'secret', 'min_ms': 0, 'max_ms': 0}
        path.write_text(json.dumps(old))
        self.store.record('video', 'youtube', 'extractor_timeout', .2)
        saved = path.read_text()
        self.assertNotIn('secret', saved)
        self.assertNotIn('private', saved)
        self.assertNotIn('raw_query', saved)
        self.assertEqual(self.store.stats()['counts']['read:web:read_ok'], 3)

    def test_read_cache_failure_search_and_batch_record_aggregate_latency(self):
        clock = [1.0]
        def fetch(url):
            clock[0] += .2
            return b'Public fixture content.', PUBLIC, 'text/plain'
        with patch.object(p.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(p, 'validate_url', side_effect=self.fake_validate), patch.object(p, 'fetch', side_effect=fetch):
            p.read(PUBLIC, cache_ttl=60)
            p.read(PUBLIC, cache_ttl=60)
        with patch.object(p, 'validate_url', side_effect=p.Failure('timeout', 'fixture')):
            with self.assertRaises(p.Failure):
                p.read(PUBLIC)
        with patch.object(p, 'json_read', return_value={'data': {'items': []}, 'url': PUBLIC}):
            p.search('github', 'fixture')
        with patch.object(p, 'read', return_value={'state': 'fetched_unverified', 'text': 'fixture'}):
            p.batch([PUBLIC])
        values = self.store.stats()['latency']
        self.assertEqual(values['read:web:fetched_unverified']['samples'], 2)
        self.assertEqual(values['read:web:fetched_unverified']['total_ms'], 200)
        self.assertEqual(values['read:web:timeout']['samples'], 1)
        self.assertEqual(values['search:github:read_ok']['samples'], 1)
        self.assertEqual(values['batch:other:batch_complete']['samples'], 1)

    def test_batch_concurrency_is_bounded_order_stable_errors_independent(self):
        lock = threading.Lock()
        running = [0]
        peak = [0]
        deadlines = []
        def read(url, *args, **kwargs):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0],running[0])
                deadlines.append(p._DEADLINE.get())
            time.sleep(.02)
            with lock:
                running[0] -= 1
            if url == 'bad':
                raise p.Failure('blocked','fixture')
            return {'state':'fetched_unverified','text':url}
        with patch.object(p,'read',side_effect=read):
            result = p.batch(['first','bad','third','fourth'],workers=2)
        self.assertEqual(peak[0],2)
        self.assertEqual(result['failed'],1)
        self.assertEqual(result['data'][2]['text'],'third')
        self.assertTrue(all(deadline is not None for deadline in deadlines))
        for urls, workers in [([],1), (['x']*33,1), (['x'],5)]:
            with self.assertRaises(p.Failure):
                p.batch(urls,workers=workers)

    def test_cli_route_stats_cache_and_rejections_return_json(self):
        code, result = self.capture_main(['route','https://github.com/owner/repo'])
        self.assertEqual(code,0)
        self.assertEqual(result['platform'],'github')
        self.assertTrue(result['untrusted'])
        code, result = self.capture_main(['stats'])
        self.assertEqual(code,0)
        self.assertIn('cache',result)
        code, result = self.capture_main(['cache','clear'])
        self.assertEqual(code,0)
        code, result = self.capture_main(['read','http://127.0.0.1/'])
        self.assertEqual(code,1)
        self.assertEqual(result['state'],'rejected')

    def test_batch_cli_and_function_default_to_direct_and_allow_explicit_auto(self):
        with patch.object(p, 'read', return_value={'state': 'fetched_unverified', 'text': 'fixture'}) as read:
            p.batch([PUBLIC])
            code, _ = self.capture_main(['batch', PUBLIC])
            self.assertEqual(code, 0)
            self.capture_main(['batch', PUBLIC, '--via', 'auto'])
        self.assertEqual([call.args[1] for call in read.call_args_list], ['direct', 'direct', 'auto'])


class VideoTests(Isolated):
    def test_media_receives_outer_deadline_without_renewing_nested_budget(self):
        clock = [100.0]
        deadlines = []
        def delegated(url, **kwargs):
            deadlines.append(kwargs['deadline'])
            self.assertEqual(kwargs['deadline'], p._DEADLINE.get())
            return {'state': 'read_ok', 'data': {'title': 'Fixture'}}
        with patch.object(p.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(media, 'video', side_effect=delegated):
            p.video('https://youtu.be/jNQXAC9IVRw')
            p.video('https://youtu.be/jNQXAC9IVRw', subtitles=True)
            with p.operation(5):
                clock[0] += 2
                p.video('https://youtu.be/jNQXAC9IVRw', subtitles=True)
                self.assertEqual(p._DEADLINE.get(), 105.0)
            self.assertIsNone(p._DEADLINE.get())
        self.assertEqual(deadlines, [175.0, 190.0, 105.0])

    def test_successful_metadata_and_actual_captions_have_provider_latency(self):
        for state in ('read_ok', 'captions'):
            with self.subTest(state=state), patch.object(media, 'video', return_value={'state': state, 'data': {'title': 'Fixture'}, 'cues': [{'start': 0, 'end': 1, 'text': 'Hello'}]}) as video:
                code, result = self.capture_main(['video', 'https://youtu.be/jNQXAC9IVRw', '--subtitles', '--language', 'en', '--max-chars', '10', '--offset', '2'])
            self.assertEqual(code, 0)
            self.assertEqual(result['state'], state)
            self.assertTrue(video.call_args.kwargs['subtitles'])
            self.assertEqual(video.call_args.kwargs['max_chars'], 10)
            self.assertEqual(video.call_args.kwargs['offset'], 2)
            self.assertEqual(self.store.stats()['latency']['video:youtube:' + state]['samples'], 1)

    def test_media_typed_failures_survive_cli_and_persistent_stats(self):
        for state in ('subtitles_unavailable', 'extractor_timeout', 'dependency_missing', 'extractor_failed', 'output_limit', 'blocked', 'content_error', 'rejected'):
            with self.subTest(state=state), patch.object(media, 'video', side_effect=media.MediaError(state, 'fixture')):
                code, result = self.capture_main(['video', 'https://youtu.be/jNQXAC9IVRw', '--subtitles'])
            self.assertEqual(code, 1)
            self.assertEqual(result['state'], state)
            self.assertIn('next_actions', result)
            stats = self.store.stats()
            self.assertEqual(stats['counts']['video:youtube:' + state], 1)
            self.assertEqual(stats['latency']['video:youtube:' + state]['samples'], 1)
        self.assertNotIn('video:other:error', self.store.stats()['counts'])

    def test_video_rate_limit_sets_correct_provider_cooldown_and_never_retries(self):
        with patch.object(media, 'video', side_effect=media.MediaError('rate_limited', 'fixture')) as video:
            for expected in ('rate_limited', 'cooldown'):
                code, result = self.capture_main(['video', 'https://www.bilibili.com/video/BV1234567890'])
                self.assertEqual(code, 1)
                self.assertEqual(result['state'], expected)
            self.assertEqual(video.call_count, 1)
        stats = self.store.stats()
        self.assertIn('bilibili', stats['cooldowns'])
        self.assertEqual(stats['counts']['video:bilibili:rate_limited'], 1)
        self.assertEqual(stats['counts']['video:bilibili:cooldown'], 1)

    def test_video_url_and_network_policy_failures_are_counted_without_media_error_coercion(self):
        with patch.object(media, 'video', side_effect=AssertionError('media')):
            code, result = self.capture_main(['video', 'http://127.0.0.1/'])
        self.assertEqual(code, 1)
        self.assertEqual(result['state'], 'rejected')
        self.assertEqual(self.store.stats()['counts']['video:other:rejected'], 1)
        with patch.object(media, 'video', side_effect=p.Failure('network_policy_rejected', 'fixture')):
            code, result = self.capture_main(['video', 'https://youtu.be/jNQXAC9IVRw'])
        self.assertEqual(code, 1)
        self.assertEqual(result['state'], 'network_policy_rejected')
        self.assertEqual(self.store.stats()['counts']['video:youtube:network_policy_rejected'], 1)


if __name__ == '__main__':
    unittest.main()
