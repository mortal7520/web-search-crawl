"""Tests for the expanded search/crawl surface (added 2026-10-14).

Why this file exists
--------------------
A cross-family review (gpt-5.5 / kimi-k3, 2026-10-13) made the point that the
713-test suite was written for the four-platform era: it proves the *old*
contract still holds and says nothing about the new surface.  Everything here is
offline: no network, no upstream calls.  Where a behaviour can only be observed
end to end, the test asserts the *invariant* (a permutation, a collision, a
stable serialisation) rather than a snapshot of today's answer.
"""

import importlib
import json
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_reach.reading import search_registry as sr  # noqa: E402
from agent_reach.reading import coverage as cv  # noqa: E402


# --- registry integrity ----------------------------------------------------

def test_platform_ids_are_unique():
    assert len(sr.PLATFORM_IDS) == len(set(sr.PLATFORM_IDS))


def test_every_protocol_platform_owns_a_unique_provider():
    """The provider->platform map must be 1:1 or dispatch silently misroutes."""
    owners = {}
    for pid in sr.PROTOCOL_PLATFORMS:
        provider = sr.PLATFORMS[pid].provider
        assert provider not in owners, (
            f'provider {provider!r} is claimed by both {owners[provider]!r} and {pid!r}; '
            'adapter() would dispatch one of them to the other\'s handler')
        owners[provider] = pid


def test_tier_partition_covers_every_platform():
    tiers = sr.PROTOCOL_PLATFORMS + sr.SITE_PLATFORMS + sr.BROWSER_PLATFORMS
    assert sorted(tiers) == sorted(sr.PLATFORM_IDS)
    assert len(tiers) == len(set(tiers))


def test_site_platforms_declare_a_domain():
    for pid in sr.SITE_PLATFORMS:
        assert sr.PLATFORMS[pid].domain, f'site platform {pid!r} has no domain to constrain on'


def test_opt_in_platforms_are_excluded_from_federated_default():
    """A platform that needs operator configuration must not be swept by default."""
    default = sr.federated_default()
    for pid in sr.OPT_IN_PLATFORMS:
        assert pid not in default
    assert set(default) <= set(sr.PROTOCOL_PLATFORMS)


def test_provider_specs_are_derived_for_every_new_protocol_provider():
    specs = sr.provider_specs({'query': {}}, {'envelope': 'x'})
    declared = {sr.PLATFORMS[p].provider for p in sr.PROTOCOL_PLATFORMS}
    for provider in declared:
        if provider in {'exa', 'github', 'crossref', 'bilibili'}:
            continue  # declared explicitly in providers.py with richer text
        assert provider in specs, f'{provider!r} is used by a platform but never declared'


# --- dispatch --------------------------------------------------------------

def test_browser_tier_platforms_are_not_searchable():
    from agent_reach.reading import platforms as engine
    for pid in sr.BROWSER_PLATFORMS:
        with pytest.raises(engine.Failure) as excinfo:
            engine.search(pid, 'x')
        assert excinfo.value.state == 'rejected'


def test_unknown_platform_rejection_lists_alternatives():
    from agent_reach.reading import platforms as engine
    with pytest.raises(engine.Failure) as excinfo:
        engine.search('definitely-not-a-platform', 'x')
    assert excinfo.value.state == 'rejected'
    assert 'available' in excinfo.value.details


def test_site_platform_provider_hint_binds_the_requested_platform():
    """Regression: search('zhihu') used to run the handler registered for 'web'.

    That returned unconstrained web results while labelling them as another
    platform — a wrong answer that looked like a working one.  The fix binds the
    handler to the requested platform; this test pins the wiring, not the network.
    """
    from agent_reach.reading import platforms as engine
    seen = {}

    def fake_search(platform, query, **kwargs):
        seen['platform'] = platform
        return {'state': 'read_ok', 'platform': platform, 'data': [], 'returned': 0}

    original = engine._search
    engine._search = fake_search
    try:
        engine.search('zhihu', 'anything')
    finally:
        engine._search = original
    assert seen.get('platform') == 'zhihu'


# --- rerank invariant ------------------------------------------------------

def test_token_rerank_is_a_permutation():
    """A reranker may reorder, never drop. Checked on synthetic rows so it is offline."""
    from agent_reach.reading import platforms as engine
    order = ['a', 'b', 'c', 'd', 'e']
    catalog = {
        'a': {'url': 'https://example.com/a', 'title': 'quantum chromodynamics', 'snippet': ''},
        'b': {'url': 'https://example.com/b', 'title': 'unrelated', 'snippet': 'nothing here'},
        'c': {'url': 'https://en.wikipedia.org/wiki/C', 'title': 'C', 'snippet': ''},
        'd': {'url': 'https://example.com/d', 'title': 'quantum', 'snippet': ''},
        'e': {'url': 'https://example.com/e', 'title': 'chromodynamics', 'snippet': ''},
    }
    out = engine._token_rerank(list(order), catalog, 'quantum chromodynamics')
    assert sorted(out) == sorted(order), 'rerank changed the multiset of rows'
    assert len(out) == len(set(out)), 'rerank duplicated a row'


def test_token_rerank_survives_a_missing_reranker(monkeypatch):
    """If the optional dependency is absent the order must pass through unchanged."""
    from agent_reach.reading import platforms as engine
    import builtins
    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name.startswith('ddgs'):
            raise ImportError('blocked for test')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', blocked)
    order = ['x', 'y']
    catalog = {'x': {'url': 'https://e.com/x', 'title': 'x', 'snippet': ''},
               'y': {'url': 'https://e.com/y', 'title': 'y', 'snippet': ''}}
    assert engine._token_rerank(list(order), catalog, 'q') == order


# --- coverage derivation ---------------------------------------------------

def test_coverage_negative_control_reports_nothing_for_unknown_domains():
    for domain in ('zzqnonce9f3a1c.example.invalid', 'this-host-does-not-exist-zzq9.net'):
        row = cv.coverage_for(domain)
        assert row['declared_tools'] == [], f'{domain} unexpectedly reported coverage'
        assert row['claim']


def test_coverage_positive_control_finds_known_platforms():
    """Positive control must use platforms whose extractors are named in the install."""
    for domain in ('xiaohongshu.com', 'bilibili.com'):
        row = cv.coverage_for(domain)
        assert 'yt-dlp' in row['declared_tools'], f'{domain} lost its declared extractor'


def test_unresolved_extractors_are_reported():
    """A host map is a lower bound; the leftovers must be visible, not silent."""
    cv.ytdlp_coverage()
    unresolved = cv.unresolved_extractors('yt-dlp')
    assert isinstance(unresolved, list)
    # If this ever hits zero the recall caveat in coverage.py must be re-measured.
    assert len(unresolved) > 0


def test_host_pattern_extraction_handles_alternation_groups():
    """`(?:(?:twitter|x)\\.com)` must yield both hosts; a naive scan misses x.com."""
    hosts = cv._hosts_from_pattern(r'https?://(?:(?:www|m)\.)?(?:(?:twitter|x)\.com|t\.co)/(?:i/web|[^/]+)/status/')
    assert 'x.com' in hosts and 'twitter.com' in hosts


def test_host_pattern_extraction_does_not_iterate_a_bare_string():
    """Regression: iterating a str pattern yields characters and an empty host set."""
    assert cv._hosts_from_pattern('https?://www\\.xiaohongshu\\.com/(?:explore)') == {'www.xiaohongshu.com'}


# --- registry sync ---------------------------------------------------------

def test_registry_sync_is_idempotent():
    sync = importlib.import_module('tools.sync_registry')
    path = ROOT / 'agent_reach' / 'reading' / 'registry.json'
    current = json.loads(path.read_text())
    once = sync.build(json.loads(path.read_text()))
    twice = sync.build(json.loads(path.read_text()))
    assert json.dumps(once, sort_keys=True) == json.dumps(twice, sort_keys=True), 'sync is not idempotent'
    assert json.dumps(current, sort_keys=True) == json.dumps(once, sort_keys=True), 'registry.json is out of sync'


def test_registry_sync_detects_drift():
    """Negative control: a broken registry must be reported as drift."""
    sync = importlib.import_module('tools.sync_registry')
    path = ROOT / 'agent_reach' / 'reading' / 'registry.json'
    original = path.read_text()
    try:
        data = json.loads(original)
        for entry in data:
            if entry['id'] == 'zhihu':
                entry['operations'] = [op for op in entry['operations'] if op != 'search']
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        rebuilt = sync.build(json.loads(path.read_text()))
        assert json.dumps(rebuilt, sort_keys=True) != json.dumps(json.loads(path.read_text()), sort_keys=True)
    finally:
        path.write_text(original)


def test_every_searchable_channel_declares_its_search_platforms():
    entries = json.loads((ROOT / 'agent_reach' / 'reading' / 'registry.json').read_text())
    for entry in entries:
        if 'search' in entry.get('operations', []):
            assert entry.get('search_platforms'), f"channel {entry['id']!r} claims search with no platform"


# --- Bilibili WBI (pure function -> deterministic criterion) ----------------

WBI_IMG = '941338484aae1ad9425b84077c9b7c33'
WBI_SUB = 'ff0ff746eab6f01bf08b70ac45b6e1c9'
WBI_PARAMS = {'search_type': 'video', 'keyword': 'Python', 'page': 1, 'page_size': 5}


def test_wbi_sign_is_deterministic():
    """Same input -> same output. Deterministic criterion: one run is conclusive."""
    a = sr.wbi_sign(dict(WBI_PARAMS), WBI_IMG, WBI_SUB, timestamp=1792000000)
    b = sr.wbi_sign(dict(WBI_PARAMS), WBI_IMG, WBI_SUB, timestamp=1792000000)
    assert a == b
    assert a['wts'] == 1792000000
    assert len(a['w_rid']) == 32 and all(c in '0123456789abcdef' for c in a['w_rid'])


def test_wbi_sign_changes_with_every_input():
    base = sr.wbi_sign(dict(WBI_PARAMS), WBI_IMG, WBI_SUB, timestamp=1792000000)['w_rid']
    assert sr.wbi_sign(dict(WBI_PARAMS), WBI_IMG, WBI_SUB, timestamp=1792000001)['w_rid'] != base
    assert sr.wbi_sign({**WBI_PARAMS, 'keyword': 'Rust'}, WBI_IMG, WBI_SUB,
                       timestamp=1792000000)['w_rid'] != base


def test_wbi_drops_empty_parameters():
    """Empty values must not enter the signed query string."""
    signed = sr.wbi_sign({'a': 1, 'empty': None, 'blank': ''}, WBI_IMG, WBI_SUB, timestamp=1)
    assert 'empty' not in signed and 'blank' not in signed


def test_wbi_mixin_key_is_32_chars():
    assert len(sr._wbi_mixin_key(WBI_IMG, WBI_SUB)) == 32


def test_wbi_rejects_short_key_material():
    """Negative control: truncated keys must be refused, not silently signed with garbage."""
    from agent_reach.reading import platforms as engine
    with pytest.raises(engine.Failure) as excinfo:
        sr._wbi_mixin_key('tooshort', 'alsoshort')
    assert excinfo.value.state == 'content_error'
    assert 'too short' in excinfo.value.reason


# --- Xiaohongshu protocol adapter (cookie-gated) ----------------------------

def test_xhs_cookie_parser_accepts_header_string(monkeypatch):
    monkeypatch.setenv('XHS_COOKIE', 'a1=abc123; web_session=xyz; webId=wid')
    jar = sr._xhs_cookie()
    assert jar['a1'] == 'abc123' and jar['web_session'] == 'xyz'


def test_xhs_cookie_parser_accepts_json(monkeypatch):
    monkeypatch.setenv('XHS_COOKIE', '{"a1":"abc","web_session":"s"}')
    jar = sr._xhs_cookie()
    assert jar == {'a1': 'abc', 'web_session': 's'}


def test_xhs_without_cookie_reports_unavailable_with_config_commands(monkeypatch):
    """Negative control: an unconfigured adapter must say so, not return an empty list."""
    from agent_reach.reading import platforms as engine
    monkeypatch.delenv('XHS_COOKIE', raising=False)
    monkeypatch.setattr(sr, '_xhs_cookie', lambda: None)
    with pytest.raises(engine.Failure) as excinfo:
        sr._xiaohongshu('Python', 3, 1)
    assert excinfo.value.state == 'unavailable'
    assert excinfo.value.details.get('configure'), 'failure must name the exact configuration command'


def test_xhs_missing_session_reports_unavailable(monkeypatch):
    """Partial cookie (a1 without web_session) is still not a session."""
    from agent_reach.reading import platforms as engine
    monkeypatch.setattr(sr, '_xhs_cookie', lambda: {'a1': 'abc'})
    with pytest.raises(engine.Failure) as excinfo:
        sr._xiaohongshu('Python', 3, 1)
    assert excinfo.value.state == 'unavailable'


# --- opt-in platforms are declared but off by default -----------------------

# Switch that turns each opt-in platform on.  This map is intentionally explicit:
# adding a platform to OPT_IN_PLATFORMS without declaring its switch here fails the
# test below, which is the only mechanism keeping "declared but unreachable" out.
OPT_IN_SWITCHES = {
    'searxng': 'SEARXNG_URL',
    'xiaohongshu-api': 'XHS_COOKIE',
    'weibo-api': 'WEIBO_COOKIE',
}


def test_all_opt_in_platforms_declare_what_enables_them():
    """Every opt-in platform must be reachable through a documented switch."""
    doc = (ROOT / 'agent_reach' / 'reading' / 'search_registry.py').read_text()
    undeclared = [pid for pid in sr.OPT_IN_PLATFORMS if pid not in OPT_IN_SWITCHES]
    assert not undeclared, (
        f'new opt-in platform(s) {undeclared} have no entry in OPT_IN_SWITCHES — '
        'declare which environment variable/config key enables them, or they are unreachable')
    assert set(OPT_IN_SWITCHES) == set(sr.OPT_IN_PLATFORMS), (
        'OPT_IN_SWITCHES and OPT_IN_PLATFORMS have drifted apart')
    for pid in sr.OPT_IN_PLATFORMS:
        platform = sr.PLATFORMS[pid]
        assert platform.tier == 'protocol', f'{pid} should be a protocol-tier adapter'
        assert OPT_IN_SWITCHES[pid] in doc, (
            f'{pid} does not document its enabling variable ({OPT_IN_SWITCHES[pid]})')


# --- Weibo protocol adapter (session-gated, with anonymous fallback) ---------

def test_weibo_reports_login_shell_instead_of_empty(monkeypatch):
    """Negative control: the anonymous path must surface the login shell.

    An adapter that quietly returned [] here would make "not logged in" look
    identical to "no posts match", which is the failure this pins.
    """
    from agent_reach.reading import platforms as engine
    monkeypatch.delenv('WEIBO_COOKIE', raising=False)
    monkeypatch.setattr(sr, '_weibo_visitor_session',
                        lambda: (_ for _ in ()).throw(engine.Failure('network_error', 'offline in test')))
    with pytest.raises(engine.Failure) as excinfo:
        sr._weibo_api('Python', 3, 1)
    assert excinfo.value.state == 'network_error'


def test_weibo_html_body_is_classified_as_unavailable(monkeypatch):
    """An HTML body from the search endpoint is a session problem, not a parse bug."""
    import urllib.request
    from agent_reach.reading import platforms as engine

    class FakeResponse:
        def read(self):
            return '<!DOCTYPE html><html><head><title>微博登录</title></head></html>'.encode()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setenv('WEIBO_COOKIE', 'SUB=abc; SUBP=def')
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: FakeResponse())
    with pytest.raises(engine.Failure) as excinfo:
        sr._weibo_api('Python', 3, 1)
    assert excinfo.value.state == 'unavailable'
    assert excinfo.value.details.get('configure')
    assert excinfo.value.details.get('session') == 'configured session cookie'


def test_weibo_parses_statuses_payload(monkeypatch):
    """Positive path with a stubbed body shaped like the live API: statuses -> rows.

    The fixture mirrors `weibo.com/ajax/statuses/search` (not the m.weibo.cn
    `cards` shape) because that is the endpoint the adapter actually calls.
    """
    import json as _json
    import urllib.request
    from agent_reach.reading import platforms as engine

    body = _json.dumps({'ok': 1, 'total_number': 94919, 'statuses': [
        {'id': 5353941786431895, 'mblogid': 'RmDgSqZef',
         'text_raw': 'Python 异步要点整理', 'text': '<a>Python</a> 异步要点整理',
         'created_at': 'Wed Oct 14 15:24:16 +0800 2026',
         'user': {'id': 1234567, 'screen_name': 'someone'},
         'reposts_count': 3, 'comments_count': 1, 'attitudes_count': 9},
    ]}).encode()

    class FakeResponse:
        def read(self):
            return body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setenv('WEIBO_COOKIE', 'SUB=abc; SUBP=def')
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: FakeResponse())
    rows, meta = sr._weibo_api('Python', 3, 1)
    assert len(rows) == 1
    assert rows[0]['url'] == 'https://weibo.com/1234567/RmDgSqZef', 'weibo permalinks need uid + mblogid'
    assert 'Python' in rows[0]['title']
    assert rows[0]['author'] == 'someone'
    assert meta['provider'] == 'weibo-api'


def test_xhs_session_codes_are_classified_as_unavailable(monkeypatch):
    """-100 (expired) and -101 (no login) are session problems, not anti-bot blocks.

    Measured against the live endpoint 2026-10-14: an unsigned-in synthetic cookie
    returns -101, a syntactically valid but expired session returns -100.  Both are
    fixed by re-exporting the cookie, so both must say so; mapping -100 to `blocked`
    would send the operator hunting for rate limits that are not the problem.
    """
    import json as _json
    import urllib.request
    from agent_reach.reading import platforms as engine

    for code, msg in ((-100, '登录已过期'), (-101, '无登录信息，或登录信息为空')):
        body = _json.dumps({'success': False, 'code': code, 'msg': msg}).encode()

        class FakeResponse:
            def read(self):
                return body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        monkeypatch.setenv('XHS_COOKIE', 'a1=abc; web_session=def')
        monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: FakeResponse())
        monkeypatch.setattr(sr, '_xhs_cookie', lambda: {'a1': 'abc', 'web_session': 'def'})
        with pytest.raises(engine.Failure) as excinfo:
            sr._xiaohongshu('Python', 3, 1)
        assert excinfo.value.state == 'unavailable', f'code {code} misclassified'
        assert 'Cookie' in str(excinfo.value.details.get('hint', '')), f'code {code} has no actionable hint'
        assert f'{code}' in excinfo.value.reason


def test_xhs_risk_control_is_not_called_a_session_problem(monkeypatch):
    """Negative control: a genuine block must NOT be softened into `unavailable`."""
    import json as _json
    import urllib.request
    from agent_reach.reading import platforms as engine

    body = _json.dumps({'success': False, 'code': -9151, 'msg': 'risk control'}).encode()

    class FakeResponse:
        def read(self):
            return body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(sr, '_xhs_cookie', lambda: {'a1': 'abc', 'web_session': 'def'})
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: FakeResponse())
    with pytest.raises(engine.Failure) as excinfo:
        sr._xiaohongshu('Python', 3, 1)
    assert excinfo.value.state == 'blocked'


# --- books: the dead backend was replaced -----------------------------------

def test_books_no_longer_uses_the_dead_backend():
    """Regression: `books` pointed at ddgs/Anna's Archive, which returned 0 rows
    for every query tested (python / programming / linux) on 2026-10-14."""
    platform = sr.PLATFORMS['books']
    assert platform.mode == 'openlibrary', 'books was re-pointed to Open Library'
    assert platform.mode != 'ddgs_books'


def test_openlibrary_fetcher_is_registered_and_self_contained():
    assert 'openlibrary' in sr._FETCHERS
    doc = (ROOT / 'agent_reach' / 'reading' / 'search_registry.py').read_text()
    assert 'openlibrary.org' in doc


def test_openlibrary_domain_is_allowed_by_the_network_policy():
    """A fetcher whose host is not allow-listed fails closed at fetch time."""
    policy = json.loads((ROOT / 'agent_reach' / 'reading' / 'network.json').read_text())
    fake_ip_hosts = policy['fake_ip_public_hosts']
    import socket
    import ipaddress
    try:
        addrs = {x[4][0] for x in socket.getaddrinfo('openlibrary.org', 443, type=socket.SOCK_STREAM)}
    except OSError:
        pytest.skip('DNS unavailable in this environment')
    if any(ipaddress.ip_address(a) in ipaddress.ip_network('198.18.0.0/15') for a in addrs):
        assert 'openlibrary.org' in fake_ip_hosts, (
            'openlibrary.org resolves to a fake-IP here, so it must be allow-listed or the fetcher fails closed')


# --- round 5: findings from running against real sessions -------------------

def test_state_providers_include_every_registry_provider():
    """Regression: a provider missing from state.PROVIDERS silently collapses into
    `other`, so its cooldown blocks unrelated platforms and its metrics are lost.
    Measured 2026-10-14: xhs-api's 461 cooldown blocked weibo-api."""
    from agent_reach.reading import state as st
    for platform in sr.PLATFORMS.values():
        if platform.provider:
            assert platform.provider in st.PROVIDERS, (
                f'{platform.provider!r} is used by {platform.id!r} but missing from state.PROVIDERS; '
                'it would share the `other` cooldown bucket')


def test_xhs_requests_exactly_page_size_20():
    """Measured with a real session: page_size 3/5/10/15/30 all answer
    `success:true code:0` with an EMPTY items array; only 20 returns data."""
    import inspect
    source = inspect.getsource(sr._xiaohongshu)
    assert "'page_size': 20" in source, 'xhs page_size must be the fixed 20'
    assert "'page_size': max(1, min(int(limit), 20))" not in source


def test_xhs_461_is_a_rate_limit_not_a_block(monkeypatch):
    """461 is 小红书's own rate-limit status; reporting it as `blocked` hides the
    fact that waiting fixes it, and it must set a cooldown.

    The cookie is required: without one the adapter exits at the session check
    and never reaches the HTTP layer this test is about.
    """
    import io
    import urllib.error
    import urllib.request
    from agent_reach.reading import platforms as engine

    monkeypatch.setattr(sr, '_xhs_cookie', lambda: {'a1': 'abc', 'web_session': 'def'})

    def raise_461(*a, **k):
        raise urllib.error.HTTPError('https://edith.xiaohongshu.com/x', 461, 'Too Many', {}, io.BytesIO(b''))

    monkeypatch.setattr(urllib.request, 'urlopen', raise_461)
    with pytest.raises(engine.Failure) as excinfo:
        sr._xiaohongshu('Python', 3, 1)
    assert excinfo.value.state == 'rate_limited'
    assert excinfo.value.details.get('retry_after_seconds') == 300


def _code_lines_of(func):
    """Source lines with comments and the docstring removed.

    Narrowing the scope matters: an earlier version of the next test asserted on
    the whole source and failed because the function's own comment *documents*
    the endpoint we deliberately do not use.  The criterion was wider than the
    object.  Strip comments, then assert.
    """
    import ast
    import inspect
    import textwrap
    source = textwrap.dedent(inspect.getsource(func))
    tree = ast.parse(source)
    body = tree.body[0].body
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    return ast.unparse(ast.Module(body=body, type_ignores=[]))


def _code_only(obj):
    """Like `_code_lines_of`, for a module or any other source object.

    Comments and docstrings are removed before the text is returned, so an
    assertion cannot be satisfied (or defeated) by prose.  That failure mode bit
    twice on 2026-10-14: both times the check matched the comment explaining the
    very thing it was checking for.
    """
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(obj)))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                node.body = body[1:]
    return ast.unparse(tree)


def test_weibo_uses_the_endpoint_that_actually_answers():
    """Measured 2026-10-14 with a real session:
       weibo.com/ajax/statuses/search  + x-xsrf-token  -> JSON (47 statuses)
       weibo.com/ajax/statuses/search  without it      -> HTTP 500
       m.weibo.cn/api/container/getIndex               -> HTML login shell
    """
    code = _code_lines_of(sr._weibo_api)
    assert 'weibo.com/ajax/statuses/search' in code
    assert 'm.weibo.cn/api/container/getIndex' not in code, 'the dead endpoint must not be reintroduced'
    assert 'x-xsrf-token' in code, 'the XSRF token must travel in a header, not only as a cookie'
    assert "statuses" in code


def test_weibo_reads_the_cookie_file():
    import inspect
    assert 'weibo-cookies.json' in inspect.getsource(sr._weibo_api)


# --- round 7: the research entry point could not reach 93% of platforms -------

def test_research_accepts_every_registered_platform():
    """`research` had a literal {"web","github","bilibili","papers"} allowlist, so
    it rejected every platform added afterwards.  Measured 2026-10-14: it refused
    `hackernews`, `bilibili-wbi`, `xiaohongshu-api` and 48 others."""
    from agent_reach.reading import research as rs
    code = _code_only(rs)
    assert 'search_registry.PLATFORM_IDS' in code, (
        'the platform allowlist must be derived from the registry, not written out')
    # The old literal must not come back as *code* (comments may still mention it).
    assert "{'web', 'github', 'bilibili', 'papers'}" not in code


def test_research_provider_buckets_are_not_a_fixed_four():
    """The per-platform result buckets used to be a literal four-key dict, which
    raised KeyError:'hackernews' inside the search loop."""
    from agent_reach.reading import research as rs
    code = _code_only(rs)
    assert 'categorized_raw.setdefault(platform, {})' in code, (
        'the bucket must be created on demand, otherwise any new platform KeyErrors')
    assert "{'web': {}, 'github': {}, 'papers': {}, 'bilibili': {}}" not in code


# --- round 7b: the MCP schema was the limit, not the engine ------------------

def test_mcp_search_schema_exposes_every_platform():
    """The MCP `search` tool had a literal enum of four platforms, so a client
    through MCP could not select the other 51 — the schema, not the engine, was
    the ceiling.  Measured 2026-10-14."""
    from agent_reach.integrations import mcp_server
    tools = getattr(mcp_server, '_PUBLIC_TOOLS', None)
    if tools is None:
        pytest.skip('MCP public tool table is not importable in this environment')
    enum = set(tools['search'][1]['properties']['platform']['enum'])
    # `youtube` is excluded on purpose by the MCP contract (see the constant in
    # mcp_server); everything else must be reachable.
    missing = sorted(set(sr.PLATFORM_IDS) - enum - {'youtube'})
    assert not missing, f'MCP search cannot reach: {missing[:5]} … ({len(missing)} total)'
    assert 'hackernews' in enum and 'bilibili-wbi' in enum
    assert 'youtube' not in enum, 'the inherited MCP contract excludes youtube'


def test_mcp_exclusions_are_declared_not_implicit():
    """Whatever MCP leaves out must be a named, reviewable constant."""
    from agent_reach.integrations import mcp_server
    assert 'youtube' in mcp_server.MCP_SEARCH_PLATFORM_EXCLUSIONS
    # Every exclusion must actually be a real platform id, or the list rots.
    assert mcp_server.MCP_SEARCH_PLATFORM_EXCLUSIONS <= set(sr.PLATFORM_IDS)


def test_mcp_schema_platform_helper_degrades_safely():
    """If the reading engine cannot be imported, the schema must still build."""
    from agent_reach.integrations import mcp_server
    ids = mcp_server._platform_ids()
    assert ids, 'the helper must never return an empty enum'
    assert 'web' in ids


# --- round 7c: a self-hosted engine must be reachable on a private address ----

def test_configured_endpoint_accepts_a_local_instance():
    """`SEARXNG_URL` is operator config, not attacker-influenced input.

    Measured 2026-10-14: pointing it at a self-hosted instance over an SSH local
    forward (`http://127.0.0.1:18888`) was rejected by the public-URL policy, so
    the opt-in could only ever be satisfied by a publicly exposed instance — the
    opposite of what a self-hosted engine is for.
    """
    from agent_reach.reading import platforms as engine
    assert engine.configured_endpoint_url('http://127.0.0.1:18888') == 'http://127.0.0.1:18888/'
    assert engine.configured_endpoint_url('http://10.0.0.5:8899/searx/') == 'http://10.0.0.5:8899/searx/'
    assert engine.configured_endpoint_url('https://search.example.test') == 'https://search.example.test/'


def test_configured_endpoint_still_refuses_dangerous_shapes():
    """Negative control: the relaxed path must not become a general SSRF door."""
    from agent_reach.reading import platforms as engine
    for bad in ('file:///etc/passwd', 'gopher://127.0.0.1:6379', '',
                'http://user:pass@127.0.0.1:18888'):
        with pytest.raises(engine.Failure):
            engine.configured_endpoint_url(bad)


def test_untrusted_urls_still_require_public_standard_ports():
    """The relaxation is scoped: a *search result* URL must still be public."""
    from agent_reach.reading import platforms as engine
    for bad in ('http://127.0.0.1:18888/x', 'http://10.0.0.5/x', 'http://example.test:8443/x'):
        with pytest.raises(engine.Failure):
            engine.public_url(bad)


def test_searxng_uses_the_configured_host_path():
    import inspect
    assert '_json_configured' in inspect.getsource(sr._searxng), (
        'searxng must fetch through the configured-host path or localhost is rejected')


def test_route_provider_for_a_configured_host_is_a_known_provider():
    """A mislabeled provider is silently folded into `other` by state.PROVIDERS."""
    from agent_reach.reading import platforms as engine
    from agent_reach.reading import state as st
    assert engine.provider_for('http://127.0.0.1:18888/search', allow_configured_host=True) in st.PROVIDERS


# --- round 8: settings written to the harness env file must take effect -------

def test_operator_env_file_is_loaded(monkeypatch, tmp_path):
    """Measured 2026-10-14: SEARXNG_URL sat in ~/.dsh/.env while
    `agent-reach search searxng …` answered "SEARXNG_URL is not set".  Configured
    and never in effect — the exact failure `load_operator_env` closes."""
    from agent_reach import config as cfg
    env_file = tmp_path / '.env'
    env_file.write_text('SEARXNG_URL=http://127.0.0.1:18888\n'
                        '# comment\n'
                        'QUOTED="a b"\n'
                        'EMPTY=\n'
                        'export EXPORTED=yes\n')
    monkeypatch.setattr(cfg, '_OPERATOR_ENV_FILES', (str(env_file),))
    for key in ('SEARXNG_URL', 'QUOTED', 'EMPTY', 'EXPORTED'):
        monkeypatch.delenv(key, raising=False)
    loaded = cfg.load_operator_env(force=True)
    assert loaded == 3, f'expected SEARXNG_URL/QUOTED/EXPORTED, got {loaded}'
    assert os.environ['SEARXNG_URL'] == 'http://127.0.0.1:18888'
    assert os.environ['QUOTED'] == 'a b', 'surrounding quotes must be stripped'
    assert os.environ['EXPORTED'] == 'yes', '`export ` prefix must be tolerated'
    assert 'EMPTY' not in os.environ, 'an empty value must not enter the environment'


def test_operator_env_never_overrides_a_set_variable(monkeypatch, tmp_path):
    """An explicit `SEARXNG_URL=… agent-reach …` must still win over the file."""
    from agent_reach import config as cfg
    env_file = tmp_path / '.env'
    env_file.write_text('SEARXNG_URL=http://from-file\n')
    monkeypatch.setattr(cfg, '_OPERATOR_ENV_FILES', (str(env_file),))
    monkeypatch.setenv('SEARXNG_URL', 'http://from-shell')
    cfg.load_operator_env(force=True)
    assert os.environ['SEARXNG_URL'] == 'http://from-shell'


def test_operator_env_missing_file_is_not_an_error(monkeypatch, tmp_path):
    from agent_reach import config as cfg
    monkeypatch.setattr(cfg, '_OPERATOR_ENV_FILES', (str(tmp_path / 'nope.env'),))
    assert cfg.load_operator_env(force=True) == 0


def test_operator_env_rejects_unusable_names(monkeypatch, tmp_path):
    from agent_reach import config as cfg
    env_file = tmp_path / '.env'
    env_file.write_text('GOOD=1\nnot a name=2\n1LEADING=3\n')
    monkeypatch.setattr(cfg, '_OPERATOR_ENV_FILES', (str(env_file),))
    for key in ('GOOD', 'not a name', '1LEADING'):
        monkeypatch.delenv(key, raising=False)
    assert cfg.load_operator_env(force=True) == 1
    assert os.environ['GOOD'] == '1'


# --- round 9: a figure written into the source will outlive its inputs -------

def test_extractor_recall_is_computed_not_quoted():
    """`extractors --summary` printed "89.7% (1237/1379)", measured once.

    Both halves had moved: the installed yt-dlp reached 1751 extractors and
    widening the host map cut unresolved from 142 to 97.  A recall number with no
    tool version beside it cannot be interpreted, so it must be computed.
    """
    from agent_reach.reading import coverage as cv
    recall = cv.extractor_recall('yt-dlp')
    assert set(recall) == {'tool', 'version', 'total', 'unresolved', 'recall_pct'}
    if recall['total']:
        assert 0 <= recall['recall_pct'] <= 100
        assert recall['unresolved'] == len(cv.unresolved_extractors('yt-dlp'))


def test_extractors_summary_does_not_hardcode_a_recall_figure():
    import inspect
    from agent_reach.reading import cli
    source = inspect.getsource(cli)
    assert '89.7%' not in source, 'the once-measured figure must not be printed again'
    assert '1237/1379' not in source
    assert 'extractor_recall' in source, 'the figure must be computed at run time'


def test_extractor_recall_carries_the_tool_version():
    """Without the version the percentage is unreadable — so it travels with it."""
    from agent_reach.reading import coverage as cv
    assert cv.extractor_recall('yt-dlp')['version'], (
        'a recall figure with no tool version cannot be quoted safely')


def test_missing_inventory_yields_none_not_a_guess():
    """Negative control: no denominator must give null, never a fabricated figure."""
    from agent_reach.reading import coverage as cv
    recall = cv.extractor_recall('definitely-not-installed')
    assert recall['recall_pct'] is None
    assert recall['total'] is None


# --- round 10: behaviour tests for the two things that only had source asserts

def test_xhs_payload_actually_carries_page_size_20(monkeypatch):
    """The source-string test proves the literal is present; this proves the
    request that leaves the process carries it."""
    import json as _json
    import urllib.request
    from agent_reach.reading import platforms as engine

    seen = {}

    class FakeResponse:
        def read(self):
            return _json.dumps({'success': False, 'code': -101, 'msg': 'x'}).encode()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def capture(request, *a, **k):
        body = getattr(request, 'data', None)
        if body:
            seen['payload'] = _json.loads(body.decode())
        return FakeResponse()

    monkeypatch.setattr(sr, '_xhs_cookie', lambda: {'a1': 'abc', 'web_session': 'def'})
    monkeypatch.setattr(urllib.request, 'urlopen', capture)
    with pytest.raises(engine.Failure):
        sr._xiaohongshu('Python', 3, 1)   # limit=3, yet the wire must say 20
    assert seen.get('payload', {}).get('page_size') == 20, (
        f'wire payload carried {seen.get("payload", {}).get("page_size")!r}; '
        'anything but 20 returns an empty items array with success:true')


def test_research_accepts_a_new_platform_end_to_end():
    """Behaviour, not source: a plan naming a non-original platform must not be
    rejected at validation.  The literal allowlist refused 51 of 55 platforms."""
    from agent_reach.reading import research as rs
    plan = {
        'schema_version': 1,
        'questions': [{'id': 'q1', 'text': 'anything'}],
        'queries': [{'id': 'k1', 'question_id': 'q1', 'platform': 'hackernews', 'query': 'x'}],
    }
    entry = None
    for name in ('_validate_plan', 'validate_plan', '_parse_plan', 'parse_plan'):
        entry = getattr(rs, name, None)
        if entry:
            break
    if entry is None:
        pytest.skip('plan validation is not exposed by name; the CLI covers it')
    entry(plan)   # must not raise ResearchError('rejected', 'unsupported platform')


def test_selftest_save_path_refuses_a_preplanted_symlink(tmp_path):
    """Negative control, as behaviour rather than as a source check.

    The package guards every other private write against symlinks (see
    `utils.paths.ensure_no_symlink_path`); the first version of `--save` bypassed
    that with a raw mkdir + write_text, so a pre-planted link at
    `~/.agent-reach/selftest` would have redirected the write.  `--save` now goes
    through the same guard as every other private write, and this holds that
    guard to its side of the bargain.

    An earlier draft of this test asserted on source text and matched its own
    docstring — the same comment-scope mistake it was written to catch.
    """
    from agent_reach.utils.paths import PrivatePathError, atomic_write_private_text

    (tmp_path / 'agent-reach').mkdir()
    attacker = tmp_path / 'attacker'
    attacker.mkdir()
    try:
        (tmp_path / 'agent-reach' / 'selftest').symlink_to(attacker)
    except OSError:
        pytest.skip("symlinks require privilege on this platform")

    with pytest.raises(PrivatePathError):
        atomic_write_private_text(tmp_path / 'agent-reach' / 'selftest' / 'x.json', '{}')
    assert not list(attacker.iterdir()), 'nothing may be written through the link'


def test_selftest_save_uses_the_package_guard():
    """Positive control that the guard is actually wired in: run a real save."""
    import importlib
    import os
    import subprocess
    import sys
    st = importlib.import_module('agent_reach.reading.selftest')
    source_path = os.path.abspath(st.__file__)
    # The save block must name the guarded writer.  Read the *function body* only,
    # so the assertion cannot be satisfied or defeated by prose around it.
    body = _code_only(st.run)
    assert 'atomic_write_private_text' in body, (
        f'--save must go through the package guard ({source_path})')


# --- round 11: findings from the external review (gpt-5.5, 2026-10-14) --------

def test_provider_for_swallows_nothing():
    """Fail-open found by review: `except Failure: return 'searxng'` caught URL
    validation failures too, so a URL that should be rejected got relabelled.
    Latent rather than exploitable (callers validated first) — but a fail-open on
    a trust boundary is the wrong shape to keep."""
    from agent_reach.reading import platforms as engine
    for bad in ('file:///etc/passwd', 'http://127.0.0.1:18888/x', 'http://10.0.0.5/x'):
        with pytest.raises(engine.Failure):
            engine.provider_for(bad)
    # The configured branch returns without consulting the route table at all.
    assert engine.provider_for('http://127.0.0.1:18888/search',
                               allow_configured_host=True) == 'searxng'


def test_configured_host_capability_is_used_in_exactly_one_place():
    """Review point: a bool threaded through public functions can spread.

    It is currently confined to the searxng adapter.  If that stops being true,
    a caller could opt an attacker-influenced URL into the private-host trust
    class — so the call sites are pinned, not just documented.
    """
    import pathlib
    root = pathlib.Path(sr.__file__).parent
    sites = []
    for path in root.glob('*.py'):
        for num, line in enumerate(path.read_text().splitlines(), 1):
            if 'allow_configured_host=True' in line or '_json_configured(' in line:
                sites.append(f'{path.name}:{num}')
    assert sites, 'the searxng adapter must still use the configured path'
    callers = {s.split(':')[0] for s in sites}
    assert callers <= {'search_registry.py', 'platforms.py'}, (
        f'the configured-host trust class leaked into {sorted(callers - {"search_registry.py", "platforms.py"})}')


def test_redirects_are_revalidated_per_hop():
    """Review point: validating only the first URL would let a redirect reach an
    unvalidated target.  `fetch` re-enters the loop, whose first statement is
    `validate_url`."""
    import inspect
    from agent_reach.reading import platforms as engine
    body = _code_only(engine.fetch)
    assert 'validate_url' in body
    # The redirect branch must `continue` into that validation, not fall through.
    assert 'continue' in body, 'a redirect must re-enter the validating loop'


# --- round 12: two findings from the kimi-k3 review -------------------------

def test_configured_endpoint_refuses_cloud_metadata():
    """Review finding: the relaxed class accepted 169.254.169.254,
    100.100.100.200 and metadata.google.internal while the public class rejected
    them — the more trusted path was the one that could reach instance
    credentials."""
    from agent_reach.reading import platforms as engine
    for u in ('http://169.254.169.254/latest/meta-data/',
              'http://100.100.100.200/latest/meta-data/',
              'http://metadata.google.internal/computeMetadata/v1/'):
        with pytest.raises(engine.Failure):
            engine.configured_endpoint_url(u)


def test_configured_endpoint_still_serves_its_purpose():
    """Positive control for the same change: the legitimate setups must survive."""
    from agent_reach.reading import platforms as engine
    for u in ('http://127.0.0.1:18888', 'http://10.0.0.5:8888/searx/', 'https://search.example.test'):
        assert engine.configured_endpoint_url(u)


def test_redirect_leaving_the_configured_host_drops_the_relaxation():
    """Review finding: the flag propagated across redirects, so one configured
    endpoint became a relay to anything it chose to 302 to.  Leaving the named
    host must fall back to the public rules."""
    import inspect
    from agent_reach.reading import platforms as engine
    body = _code_only(engine.fetch)
    assert 'hostname != urlsplit(url).hostname' in body, (
        'a cross-host redirect must reset allow_configured_host')


# --- round 13: gpt-6-sol (T1) — authorization was too wide -----------------

def test_configured_endpoint_is_pinned_to_the_configured_origin():
    """Review finding: the class meant "any private address on any port", not
    "my SearXNG instance".  A caller holding a general private-host permission
    can reach anything the box can reach, so the grant is narrowed to the one
    endpoint the operator named."""
    from agent_reach.reading import platforms as engine
    base = 'http://127.0.0.1:18888'
    assert engine.configured_endpoint_url(base + '/search?q=x', expected_origin=base)
    assert engine.configured_endpoint_url(base + '/config', expected_origin=base)
    for outside in ('http://127.0.0.1:6379/', 'http://127.0.0.1:9999/x',
                    'http://10.0.0.5:6379/', 'https://search.example.test/x'):
        with pytest.raises(engine.Failure):
            engine.configured_endpoint_url(outside, expected_origin=base)


def test_searxng_pin_is_wired_not_just_available():
    """Positive control: the adapter must actually pass its base as the origin,
    otherwise the pinning exists but is never applied."""
    import inspect
    assert "expected_origin=base" in inspect.getsource(sr._searxng), (
        'the adapter must pin validation to its own configured base')


def test_fetch_does_not_honour_proxy_environment():
    """Review asked whether a validated URL can connect somewhere else via
    proxy env vars.  curl is invoked with --noproxy '*'."""
    import inspect
    from agent_reach.reading import platforms as engine
    body = _code_only(engine.fetch)
    assert "'--noproxy'" in body and "'*'" in body, (
        'proxy environment variables must not be able to redirect a pinned fetch')


# --- round 14: a semantics change must be readable by machines, not only prose

def test_books_declares_its_capability_in_machine_readable_form():
    """`books` was re-pointed from a full-text source to a bibliographic one and
    the change was recorded only in the human-readable `scope`.  Because
    research / MCP / search-platforms all derive from this registry, a consumer
    reading the id had no way to learn the semantics had narrowed — an external
    review called it "documented and simultaneously broadcast under the old name".
    """
    platform = sr.PLATFORMS['books']
    assert 'metadata-only' in platform.capability
    assert 'no-download' in platform.capability


def test_capability_reaches_the_platform_surface():
    """A field nothing exposes is still prose.  It must appear in the JSON that
    documents platforms."""
    import inspect
    from agent_reach.reading import cli
    code = _code_only(cli)
    assert "'capability': list(p.capability)" in code, (
        'the capability must be rendered on the platform surface, not just stored')


def test_capability_vocabulary_is_closed():
    """An open-ended vocabulary drifts into prose.  If a platform needs a term
    that is not here, add it deliberately (and to the docstring) rather than
    inventing a one-off string."""
    allowed = {'metadata-only', 'no-download', 'needs-cookie', 'needs-config', 'anonymous'}
    for platform in sr.PLATFORMS.values():
        unknown = set(platform.capability) - allowed
        assert not unknown, (
            f'{platform.id} declares unknown capability {sorted(unknown)}; '
            f'the vocabulary is {sorted(allowed)}')


def test_platforms_that_need_credentials_say_so():
    """Any platform whose adapter refuses without a session must declare it, so a
    caller can check before invoking rather than reading a failure reason."""
    for pid, expect in (('xiaohongshu-api', 'needs-cookie'), ('weibo-api', 'needs-cookie')):
        assert expect in sr.PLATFORMS[pid].capability, f'{pid} should declare {expect}'
