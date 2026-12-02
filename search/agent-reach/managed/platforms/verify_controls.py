"""Offline adversarial tests. Not a claim that real platforms always work."""
import json
from unittest.mock import patch
import unittest
import platforms as p


class Controls(unittest.TestCase):
    def test_reject_private_and_userinfo(self):
        for url in ('http://127.0.0.1:8188', 'http://192.168.1.1', 'http://[::1]',
                    'http://2130706433', 'http://198.18.0.1', 'https://a:b@example.com'):
            with self.subTest(url=url), self.assertRaises(p.Failure):
                p.validate_url(url)

    def test_dns_private_and_fake_unknown(self):
        for ip in ('127.0.0.1', '10.0.0.2', '169.254.169.254', '198.18.0.5'):
            with patch.object(p.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', (ip, 443))]):
                with self.assertRaises(p.Failure):
                    p.validate_url('https://not-allowlisted.example.org')

    def test_fake_allowlist_not_prefix(self):
        with patch.object(p.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', ('198.18.0.5', 443))]):
            self.assertEqual(p.validate_url('https://example.com')[1], '198.18.0.5')
            with self.assertRaises(p.Failure):
                p.validate_url('https://example.com.evil.org')

    def test_redirect_private_denied_before_second_request(self):
        def curl(cmd, **kwargs):
            from pathlib import Path
            from types import SimpleNamespace
            Path(cmd[cmd.index('--dump-header')+1]).write_text('HTTP/1.1 302 Found\nLocation: http://127.0.0.1:8188\n')
            return SimpleNamespace(returncode=0, stdout='302')
        with patch.object(p.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', ('93.184.216.34', 443))]), patch.object(p.subprocess, 'run', side_effect=curl) as run:
            with self.assertRaises(p.Failure):
                p.fetch('https://example.com')
            self.assertEqual(run.call_count, 1)

    def test_generic_json_success_code_200(self):
        with patch.object(p, 'validate_url', return_value=('https://example.com', '93.184.216.34')), patch.object(p, 'fetch', return_value=(b'{"code":200,"data":[1]}', 'https://example.com', 'application/json')):
            self.assertEqual(p.read('https://example.com')['data']['code'], 200)

    def test_challenge_not_success(self):
        body = b'<title>Just a moment</title><p>' + b'Verify you are human. '*20 + b'</p>'
        with patch.object(p, 'validate_url', return_value=('https://example.com', '93.184.216.34')), patch.object(p, 'fetch', return_value=(body, 'https://example.com', 'text/html')):
            with self.assertRaises(p.Failure) as cm:
                p.read('https://example.com')
            self.assertEqual(cm.exception.state, 'blocked')

    def test_url_alone_cannot_pass_content_probe(self):
        with patch.object(p, 'read', return_value={'state':'fetched_unverified','url':'https://example.com/MAGIC', 'text':'wrong cached content'}):
            result = p.probe({'id':'fixture','scope':'test','probe':{'op':'read','url':'https://example.com/MAGIC','expect':'MAGIC'}})
            self.assertEqual(result['state'], 'content_error')

    def test_cached_wrong_body_not_success(self):
        with patch.object(p, 'read', return_value={'state':'fetched_unverified','title':'Test Document','text':'Wrong cached article'}):
            result = p.probe({'id':'fixture','scope':'test','probe':{'op':'read','url':'https://example.com','expect':'Example Domain'}})
            self.assertEqual(result['state'], 'content_error')


if __name__ == '__main__':
    unittest.main()
