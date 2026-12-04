#!/usr/bin/env python3
"""Anonymous public routing/read/search CLI; availability is separate from capability."""
import argparse
import calendar
from collections import deque
import concurrent.futures
import contextlib
import contextvars
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
import urllib.request

import feedparser
from agent_reach.utils.url import normalize_public_http_url
from ..utils.text import scrub_url_credentials
from . import _subproc
from .state import State, MAX_TTL
from . import platform_fallback, platform_federation, platform_search
from .platform_context import (
    Failure, HostLimiter, MAX_BATCH, MAX_WORKERS, OP_SECONDS, _DEADLINE, _HOST_LIMITER,
    _READ_LOCK_GUARD, _READ_LOCKS, cache_flight, now, operation, public_url, remaining, remaining_safe,
)
from .platform_fallback import _attach_fallback_failures, _race_tier1_engines
from .platform_paid_fields import (
    _PAID_ENGINE_SPECS, _dot_get, _extract_paid_rows, _first_field, _paid_payload_and_url,
)
from .platform_results import (
    _JS_INSTRUCTION, _SHELL_BOILERPLATE, _SHELL_INSTRUCTION, _SHELL_TITLE, _ShellEvidence,
    _crossref_date, _date, _has_matching_rows, _page, _plain, _reject_shell, _token_rerank,
    canonical_result_url, failure_result, input_json, normalize_results,
)

HERE = Path(__file__).resolve().parent
# Locate the existing shared runtime from a source checkout or installed wheel.
CENTER = next(
    (
        p for p in (
            Path(os.environ.get('WSC_APP_ROOT', r'D:\Apps\WebSearchCrawl')),
            *HERE.parents,
        )
        if (p / 'venv/Scripts/yt-dlp.exe').is_file()
        or (p / 'web-tools/python/bin/python').is_file()
    ),
    HERE.parents[1],
)
REGISTRY = HERE / 'registry.json'
MAX_BYTES = 2 * 1024 * 1024
_DNS_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)
_EXA_LOCK = threading.Lock()
_EXA_SCHEMA = None
_EXA_FAILURE = None
_EXA_FAILURE_AT = 0.0
_TRANSIENT_EXA_STATES = frozenset({'cooldown', 'rate_limited', 'timeout', 'network_error'})
STATE = State()


class Fetched(tuple):
    def __new__(cls, body, url, content_type, metadata):
        result = super().__new__(cls, (body, url, content_type))
        result.http = metadata
        return result


def state_call(method, *args):
    try:
        return getattr(STATE, method)(*args)
    except (OSError, ValueError, TypeError):
        # A read-only home must not stop an otherwise usable public reader.
        return None


def record_operation(operation, provider, state, started):
    state_call('record', operation, provider, state, max(0, time.monotonic() - started))


def check_cooldown(provider):
    seconds = state_call('cooldown', provider) or 0
    if seconds:
        raise Failure('cooldown', 'Provider cooldown is active; select another public route',
                      provider=provider, retry_after_seconds=int(seconds) + 1)


def configured_endpoint_url(url, *, expected_origin=None):
    """Validate an endpoint the *operator* put in configuration.

    This is deliberately a different trust class from `public_url`.  That one
    guards against fetching URLs an attacker could influence (search results,
    page content, query parameters), so it insists on a public host and a
    standard port.  A base URL written into `SEARXNG_URL` by the person running
    this tool is not attacker-controlled, and insisting on public-address
    reachability makes the honest setups impossible — measured 2026-10-14: a
    self-hosted SearXNG reached over an SSH local forward (`http://127.0.0.1:18888`)
    was rejected outright, so the opt-in could only ever be satisfied by a
    publicly exposed instance.

    ``expected_origin`` narrows the authorization to *the one endpoint that was
    configured*.  Without it the class means "any private address on any port",
    which is a far wider grant than "my SearXNG instance" — an external review
    called that out as the design's main flaw, and it is right: a caller holding
    a general private-host permission can reach anything the box can reach.

    Still refused, always: non-HTTP(S) schemes, credentials embedded in the URL,
    cloud metadata endpoints, and link-local addresses.  The metadata ban was
    added after a review showed the relaxed class accepted `169.254.169.254`,
    `100.100.100.200` and `metadata.google.internal` while the public class
    rejected them — the *more* trusted path was the one that could reach
    instance credentials.
    """
    try:
        source = str(url).strip()
        if not source or len(source) > 8192:
            raise ValueError()
        parsed = urlsplit(source)
        if parsed.scheme.lower() not in ('http', 'https'):
            raise ValueError()
        if parsed.username or parsed.password:
            raise Failure('rejected', 'Configured endpoint URL must not embed credentials')
        host = (parsed.hostname or '').lower().rstrip('.')
        if not host:
            raise ValueError()
        if host in _METADATA_HOSTS or _is_link_local(host):
            raise Failure('rejected',
                          'Configured endpoint may not point at a cloud metadata address',
                          host=host)
        port = parsed.port
        if expected_origin is not None:
            want = urlsplit(str(expected_origin))
            want_host = (want.hostname or '').lower().rstrip('.')
            if parsed.scheme.lower() != want.scheme.lower() or host != want_host or port != want.port:
                raise Failure('rejected',
                              'URL is outside the configured endpoint '
                              '(scheme/host/port must match the configured base)',
                              expected=want_host, got=host)
        authority = f'[{host}]' if ':' in host else host
        if port:
            authority += f':{port}'
        return urlunsplit((parsed.scheme.lower(), authority, parsed.path or '/', parsed.query, ''))
    except (ValueError, UnicodeError, AttributeError):
        raise Failure('rejected', 'Configured endpoint must be a plain http(s) URL without embedded credentials') from None


def _find_curl():
    sys_root = os.environ.get('SystemRoot') or r'C:\Windows'
    sys_curl = str(Path(sys_root) / 'System32' / 'curl.exe')
    cands = [
        os.environ.get('WSC_CURL_BIN'),
        sys_curl if os.name == 'nt' else None,
        '/usr/bin/curl' if os.name != 'nt' else None,
    ]
    if os.name != 'nt':
        cands.append(shutil.which('curl'))
    for cand in cands:
        if cand and Path(cand).is_file():
            return str(cand)
    return sys_curl if os.name == 'nt' else '/usr/bin/curl'


def _resolve_exec_cmd(cmd):
    """Resolve Node JS entrypoints (mcporter/opencli/open-websearch) directly to avoid .cmd quoting bugs."""
    if not cmd:
        return cmd
    head = str(cmd[0])
    app_root = Path(os.environ.get('WSC_APP_ROOT', r'D:\Apps\WebSearchCrawl'))
    if head in ('mcporter', 'opencli', 'open-websearch'):
        node_cands = [
            r'C:\Program Files\nodejs\node.exe' if os.name == 'nt' else None,
            shutil.which('node'),
            shutil.which('node.exe') if os.name == 'nt' else None,
        ]
        node_bin = next((c for c in node_cands if c and Path(c).is_file()), None)
        rel_map = {
            'mcporter': 'node-tools/node_modules/mcporter/dist/cli.js',
            'opencli': 'node-tools/node_modules/@jackwener/opencli/dist/src/main.js',
            'open-websearch': 'node-tools/node_modules/open-websearch/build/index.js',
        }
        pkg_rel = app_root / rel_map[head]
        if not pkg_rel.is_file() and head == 'open-websearch' and os.name != 'nt':
            wsl_js = Path('/mnt/d/Apps/WebSearchCrawl') / rel_map['open-websearch']
            if wsl_js.is_file():
                pkg_rel = wsl_js
        if node_bin and pkg_rel.is_file():
            return [str(node_bin), str(pkg_rel), *cmd[1:]]
        resolved = shutil.which(head) or (shutil.which(head + '.cmd') if os.name == 'nt' else None)
        if resolved:
            return [resolved, *cmd[1:]]
    if head == 'yt-dlp' and not Path(head).is_file():
        import sys as _sys
        cands = [
            app_root / 'venv/Scripts/yt-dlp.exe',
            Path(_sys.executable).resolve().parent / ('yt-dlp.exe' if os.name == 'nt' else 'yt-dlp'),
        ]
        if os.name != 'nt':
            cands.append(shutil.which('yt-dlp'))
        for cand in cands:
            if cand and Path(cand).is_file():
                return [str(cand), *cmd[1:]]
    return list(cmd)


# Cloud instance-credential endpoints.  They answer over plain HTTP on addresses
# that are not "public" by any normal definition, which is exactly why a relaxed
# trust class has to name them rather than rely on a public/private split.
_METADATA_HOSTS = frozenset({
    'metadata.google.internal', 'metadata.goog', 'metadata',
    'instance-data', 'metadata.azure.com',
})


def _is_link_local(host):
    """169.254.0.0/16 and the Alibaba/Tencent metadata address 100.100.100.200."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_link_local:
        return True
    return str(ip) == '100.100.100.200'


def _resolve(host, port):
    """Bound resolver waiting and concurrent DNS; abandoned workers are daemon threads."""
    timeout = min(8, remaining())
    if not _DNS_SLOTS.acquire(timeout=timeout):
        raise Failure('timeout', 'Public DNS resolver concurrency budget exhausted')
    output = queue.Queue(maxsize=1)
    def resolve():
        try:
            output.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError:
            output.put(None)
        finally:
            _DNS_SLOTS.release()
    threading.Thread(target=resolve, daemon=True).start()
    try:
        addresses = output.get(timeout=min(timeout, remaining()))
    except queue.Empty:
        raise Failure('timeout', 'Public DNS resolution timed out') from None
    if addresses is None:
        raise Failure('network_error', 'Public DNS resolution failed')
    return {x[4][0] for x in addresses}


def validate_url(url, *, allow_configured_host=False, expected_origin=None):
    """Normalize a URL and pin it to one public address.

    ``allow_configured_host=True`` is for endpoints the *operator* configured
    (currently `SEARXNG_URL`).  It skips the public-address and standard-port
    requirements — a self-hosted instance reached over an SSH local forward is
    the normal case, and `public_url` made it impossible — while still pinning
    DNS and still refusing URLs with embedded credentials.  Untrusted input
    (search results, page links, query parameters) must never take this path.
    """
    source = (configured_endpoint_url(url, expected_origin=expected_origin)
              if allow_configured_host else public_url(url))
    p = urlsplit(source)
    addresses = _resolve(p.hostname, p.port or (443 if p.scheme == 'https' else 80))
    if allow_configured_host:
        # Operator-opted-in host: accept private/loopback targets, keep the pin.
        if not addresses:
            raise Failure('network_error', 'Configured endpoint did not resolve')
        return source, sorted(addresses, key=lambda x: (':' in x, x))[0]
    network = json.loads((HERE / 'network.json').read_text(encoding='utf-8'))
    trusted_fake = p.hostname in network['fake_ip_public_hosts'] and p.scheme == 'https'
    _nat64_net = ipaddress.IPv6Network('64:ff9b::/96')

    def _is_strict_global(cand):
        return (
            cand.is_global
            and not cand.is_multicast
            and not cand.is_unspecified
            and not cand.is_reserved
            and not cand.is_loopback
            and not cand.is_link_local
            and not cand.is_private
        )

    def allowed(address):
        ip = ipaddress.ip_address(address)
        if trusted_fake and ip in ipaddress.ip_network('198.18.0.0/15'):
            return True
        if not _is_strict_global(ip):
            return False
        if isinstance(ip, ipaddress.IPv6Address):
            for inner in (ip.ipv4_mapped, ip.sixtofour):
                if inner is not None and not _is_strict_global(inner):
                    return False
            if ip in _nat64_net:
                nat64_v4 = ipaddress.IPv4Address(ip.packed[-4:])
                if not _is_strict_global(nat64_v4):
                    return False
        return True

    if not addresses or any(not allowed(x) for x in addresses):
        raise Failure('network_policy_rejected', 'DNS target is non-public or a fake-IP host outside network.json')
    return source, sorted(addresses, key=lambda x: (':' in x, x))[0]


def entries():
    return json.loads(REGISTRY.read_text(encoding='utf-8'))


def route(url, *, allow_configured_host=False):
    """Local URL classification only: no DNS, tool invocation, probe or fetch.

    ``allow_configured_host`` accepts an operator-configured endpoint (see
    ``configured_endpoint_url``); routing is a label lookup, so a private host is
    fine here — it is the *fetch* step that enforces public reachability.
    """
    source = configured_endpoint_url(url) if allow_configured_host else public_url(url)
    host = urlsplit(source).hostname
    match = next((e for e in entries() if any(host == h or host.endswith('.' + h) for h in e.get('hosts', []))), None)
    match = match or next(e for e in entries() if e['id'] == 'web')
    preferred = match.get('preferred', 'direct')
    if match['id'] == 'web' and re.search(r'/(feed|rss|atom)(\b|[./])|\.(rss|atom|xml)$', urlsplit(source).path, re.I):
        match = next(e for e in entries() if e['id'] == 'rss')
        preferred = 'direct'
    command = 'agent-reach video URL' if preferred == 'video' else 'Use an available browser for this public URL' if preferred == 'browser' else 'agent-reach read URL --via auto'
    return {'state': 'routed', 'url': source, 'platform': match['id'], 'preferred': preferred,
            'scope': match['scope'], 'next_action': command, 'network_checked': False,
            'fallbacks': ['direct', 'jina', 'browser', 'client-native'] if match.get('jina_auto') else ['browser', 'client-native'],
            'note': 'Routing is local capability information; it does not establish installed tools or successful access.'}


def provider_for(url, *, allow_configured_host=False):
    """Metrics label for a fetch.

    The configured-endpoint branch returns *before* touching the route table and
    swallows nothing.  An earlier version wrapped `route()` in
    ``except Failure: return 'searxng'`` — which meant any URL-validation failure
    would be silently relabelled instead of raised.  It was latent rather than
    exploitable (callers validate first), but a fail-open on a trust boundary is
    the wrong shape to keep around for a caller that changes the order later.
    A reviewer found it; nothing is caught here now.
    """
    if allow_configured_host:
        # Operator-configured endpoint (today only SEARXNG_URL).  Named here so
        # its metrics and cooldown stay separable rather than folding into `web`;
        # must exist in state.PROVIDERS or the label is silently dropped.
        return 'searxng'
    provider = route(url)['platform']
    return provider if provider in {'github', 'bilibili', 'youtube', 'papers', 'jina'} else 'web'


def _pooled_inproc_fetch(url, port, address, seconds, conditional=None):
    """Fast zero-subprocess HTTP/2 pooled fetch with DNS IP-pinning (replaces per-hop TempDir + curl.exe)."""
    if os.environ.get('WSC_CURL_SUBPROCESS_ONLY') == '1' or os.environ.get('WSC_CURL_BIN'):
        return None
    if getattr(subprocess.run, '__module__', '') != 'subprocess':
        return None
    try:
        import sys as _sys
        repo_root = str(HERE.parents[3])
        if repo_root not in _sys.path and (HERE.parents[3] / 'wsc').is_dir():
            _sys.path.insert(0, repo_root)
        from wsc.registry import get_registry

        reg = get_registry()
        tp_mod = reg.get_capsule_module('transport_pool')
        if tp_mod is None:
            return None
        ic_mod = reg.get_capsule_module('identity_coherence')
        CURL_POOL = tp_mod.CURL_POOL
        hdrs = ic_mod.coherent_chrome_headers() if ic_mod else {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/158.0.0.0 Safari/537.36'}
    except Exception:
        return None

    p = urlsplit(url)
    host = (p.hostname or '').strip('[]').lower()
    clean_ip = str(address).strip('[]')
    hdrs['Accept'] = 'application/json, text/markdown;q=0.95, text/html;q=0.9, application/xml;q=0.85, */*;q=0.8'
    hdrs['Accept-Encoding'] = 'gzip, deflate, br, zstd'
    sent_cond = False
    if conditional and conditional.get('url') == url:
        for key, header in (('etag', 'If-None-Match'), ('last_modified', 'If-Modified-Since')):
            val = conditional.get(key)
            if isinstance(val, str) and 0 < len(val) <= 1024 and not re.search(r'[\x00-\x1f\x7f]', val):
                hdrs[header] = val
                sent_cond = True
    try:
        with CURL_POOL.borrow() as sess:
            CURL_POOL.apply_ip_pin(sess, host, int(port), clean_ip)
            r = sess.get(
                url,
                headers=hdrs,
                timeout=max(0.5, min(12.0, float(seconds))),
                proxies={'http': None, 'https': None},
                allow_redirects=False,
                stream=True,
            )
            code = int(r.status_code)
            rmap = {str(k).lower(): str(v)[:1024] for k, v in (r.headers or {}).items()}
            chunks = []
            total = 0
            if not (300 <= code < 400 or code == 304):
                try:
                    for ch in r.iter_content():
                        if not ch:
                            continue
                        total += len(ch)
                        if total > MAX_BYTES:
                            raise Failure('content_error', 'Response absent or exceeds 2 MiB')
                        chunks.append(ch)
                finally:
                    with contextlib.suppress(Exception):
                        r.close()
            else:
                with contextlib.suppress(Exception):
                    r.close()
            return code, b''.join(chunks), rmap, sent_cond
    except Failure:
        raise
    except Exception:
        return None


def fetch(url, *, conditional=None, allow_configured_host=False, expected_origin=None):
    """DNS-pin each hop, share one budget, ignore curl credentials/config/proxy.

    ``allow_configured_host`` is threaded through to :func:`validate_url` and is
    only for operator-configured endpoints (see its docstring).
    """
    with operation():
        for _ in range(6):
            url, address = validate_url(url, allow_configured_host=allow_configured_host,
                                        expected_origin=expected_origin)
            p = urlsplit(url)
            provider = provider_for(url, allow_configured_host=allow_configured_host)
            check_cooldown(provider)
            port = p.port or (443 if p.scheme == 'https' else 80)
            address = f'[{address}]' if ':' in address else address
            seconds = remaining()
            limiter = _HOST_LIMITER.get()
            fast_res = None
            with limiter.acquire(p.hostname) if limiter else contextlib.nullcontext():
                fast_res = _pooled_inproc_fetch(url, port, address, remaining(), conditional=conditional)
            if fast_res is not None:
                code, raw_body, rmap, sent_condition = fast_res
                metadata = {
                    'url': url, 'status': code, 'etag': rmap.get('etag', ''),
                    'last_modified': rmap.get('last-modified', ''), 'cache_control': rmap.get('cache-control', ''),
                    'vary': rmap.get('vary', ''), 'age': rmap.get('age', ''), 'date': rmap.get('date', ''),
                }
                if code == 304:
                    if not sent_condition:
                        raise Failure('http_error', 'Unsolicited HTTP 304')
                    return Fetched(b'', url, rmap.get('content-type', ''), metadata)
                if 300 <= code < 400:
                    loc = rmap.get('location', '').strip()
                    if not loc:
                        raise Failure('content_error', 'Redirect lacks Location')
                    target = urljoin(url, loc)
                    if allow_configured_host and urlsplit(target).hostname != urlsplit(url).hostname:
                        allow_configured_host = False
                    url = target
                    continue
                rate_limit = code == 429 or (code == 403 and rmap.get('x-ratelimit-remaining', '').strip() == '0')
                if rate_limit:
                    cooldown = 300
                    ra = rmap.get('retry-after', '').strip()
                    if ra.isdigit():
                        cooldown = int(ra)
                    state_call('cooldown', provider, max(1, min(cooldown, MAX_TTL)))
                    raise Failure('rate_limited', f'HTTP {code}; provider cooldown set', provider=provider)
                if code >= 400:
                    state = 'blocked' if code in (401, 403, 412) else 'http_error'
                    raise Failure(state, f'HTTP {code}')
                if code < 200 or code >= 300:
                    raise Failure('http_error', f'HTTP {code}')
                if rmap.get('cf-mitigated', '').strip().lower() == 'challenge':
                    raise Failure('blocked', 'Cloudflare challenge response header')
                return Fetched(raw_body, url, rmap.get('content-type', ''), metadata)
            with tempfile.TemporaryDirectory(prefix='cap-public-') as tmp:
                body, headers = Path(tmp) / 'body', Path(tmp) / 'headers'
                cmd = [_find_curl(), '--disable', '--silent', '--show-error', '--noproxy', '*',
                       '--proto', '=http,https', '--connect-timeout', str(min(8, seconds)),
                       '--max-time', str(max(.01, seconds - .05)), '--max-filesize', str(MAX_BYTES),
                       '--resolve', f'{p.hostname}:{port}:{address}',
                       '--user-agent', 'agent-reach/2.0 (anonymous public reader)',
                       '--dump-header', str(headers), '--output', str(body), '--write-out', '%{http_code}', url]
                sent_condition = False
                if conditional and conditional.get('url') == url:
                    for key, header in (('etag', 'If-None-Match'), ('last_modified', 'If-Modified-Since')):
                        value = conditional.get(key)
                        if isinstance(value, str) and 0 < len(value) <= 1024 and not re.search(r'[\x00-\x1f\x7f]', value):
                            cmd[-1:-1] = ['--header', header + ': ' + value]
                            sent_condition = True
                try:
                    limiter = _HOST_LIMITER.get()
                    with limiter.acquire(p.hostname) if limiter else contextlib.nullcontext():
                        seconds = remaining()
                        proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=seconds)
                except subprocess.TimeoutExpired:
                    raise Failure('timeout', 'Public request exhausted total operation budget') from None
                except OSError:
                    raise Failure('unavailable', 'curl is unavailable') from None
                if proc.returncode:
                    state = 'timeout' if proc.returncode == 28 else 'content_error' if proc.returncode == 63 else 'network_error'
                    raise Failure(state, f'curl exit {proc.returncode}; no credential fallback')
                try:
                    code = int(proc.stdout.strip())
                except ValueError:
                    raise Failure('content_error', 'Invalid HTTP status response') from None
                if not headers.is_file() or headers.stat().st_size > 65536:
                    raise Failure('content_error', 'HTTP headers absent or too large')
                hdr = headers.read_text(encoding='utf-8', errors='replace')
                def field(name):
                    values = re.findall(r'(?im)^' + re.escape(name) + r':\s*([^\r\n]*)$', hdr)
                    return values[-1].strip()[:1024] if values else ''
                metadata = {'url': url, 'status': code, 'etag': field('etag'),
                            'last_modified': field('last-modified'), 'cache_control': field('cache-control'),
                            'vary': field('vary'), 'age': field('age'), 'date': field('date')}
                if code == 304:
                    if not sent_condition:
                        raise Failure('http_error', 'Unsolicited HTTP 304')
                    return Fetched(b'', url, field('content-type'), metadata)
                if 300 <= code < 400:
                    loc = re.findall(r'(?im)^location:\s*(.+)$', hdr)
                    if not loc:
                        raise Failure('content_error', 'Redirect lacks Location')
                    target = urljoin(url, loc[-1].strip())
                    # The configured trust class is scoped to the host the operator
                    # named.  A redirect that leaves that host is followed under the
                    # *public* rules instead, otherwise one configured endpoint
                    # becomes a relay to anything it chooses to 302 to.  An
                    # external review asked which class each hop uses; the answer
                    # used to be "the same one", which was the bug.
                    if allow_configured_host and urlsplit(target).hostname != urlsplit(url).hostname:
                        allow_configured_host = False
                    url = target
                    continue
                rate_limit = code == 429 or (code == 403 and re.search(r'(?im)^x-ratelimit-remaining:\s*0\s*$', hdr))
                if rate_limit:
                    retry = re.findall(r'(?im)^retry-after:\s*(.+)$', hdr)
                    cooldown = 300
                    if retry:
                        try:
                            cooldown = int(retry[-1].strip())
                        except ValueError:
                            from email.utils import parsedate_to_datetime
                            with contextlib.suppress(ValueError, TypeError, OverflowError):
                                cooldown = (parsedate_to_datetime(retry[-1].strip()) - dt.datetime.now(dt.timezone.utc)).total_seconds()
                    state_call('cooldown', provider, max(1, min(cooldown, MAX_TTL)))
                    raise Failure('rate_limited', f'HTTP {code}; provider cooldown set', provider=provider)
                if code >= 400:
                    state = 'blocked' if code in (401, 403, 412) else 'http_error'
                    raise Failure(state, f'HTTP {code}')
                if code < 200 or code >= 300:
                    raise Failure('http_error', f'HTTP {code}')
                if re.search(r'(?im)^cf-mitigated:\s*challenge', hdr):
                    raise Failure('blocked', 'Cloudflare challenge response header')
                if not body.is_file() or body.stat().st_size > MAX_BYTES:
                    raise Failure('content_error', 'Response absent or exceeds 2 MiB')
                types = re.findall(r'(?im)^content-type:\s*(.+)$', hdr)
                return Fetched(body.read_bytes(), url, types[-1].strip() if types else '', metadata)
        raise Failure('content_error', 'Redirect limit exceeded')


def json_read(url, *, bilibili_strict=True, allow_configured_host=False, expected_origin=None):
    """Fetch JSON, with Bilibili's non-zero-code convention mapped to typed states.

    ``bilibili_strict=False`` lets a caller that legitimately expects a non-zero
    Bilibili code do its own interpretation.  Needed because ``/x/web-interface/nav``
    answers ``code=-101`` (anonymous) *and still returns ``wbi_img``* — the WBI keys
    are not login-gated, so treating every non-zero code on this host as an error
    made the whole WBI path unreachable even though the data was in the response.
    """
    body, final, _ = fetch(url, allow_configured_host=allow_configured_host,
                           expected_origin=expected_origin)
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeError):
        raise Failure('content_error', 'Expected JSON; got another response') from None
    if (bilibili_strict and urlsplit(final).hostname == 'api.bilibili.com'
            and isinstance(obj, dict) and obj.get('code', 0) != 0):
        state = 'rate_limited' if obj.get('code') in {-412, -509, -799} else 'blocked'
        if state == 'rate_limited':
            state_call('cooldown', 'bilibili', 300)
        raise Failure(state, 'Bilibili API returned an error payload')
    return {'state': 'read_ok', 'url': final, 'data': obj}


def extract_document(document, url):
    from . import content
    try:
        return content.extract_html(document, url)
    except content.ContentLimitError as exc:
        raise Failure('content_error', exc.reason, extraction_limit=exc.limit, maximum=exc.maximum) from None


def _read_once(source, via, kind, conditional=None, browser_options=None):
    from . import content
    shell_html = ''
    if via == 'browser':
        if kind != 'auto':
            raise Failure('rejected', 'Browser DOM reader supports HTML documents only')
        from . import browser
        try:
            capture = browser.read_dom(source, center=CENTER, validate_url=validate_url,
                                       deadline=_DEADLINE.get(), **(browser_options or {}))
        except browser.BrowserError as exc:
            raise Failure(exc.state, exc.reason) from None
        result = extract_document(capture['html'], capture['url'])
        _reject_shell(result, capture['html'])
        result.update(state='fetched_unverified', url=source, resolved_url=capture['url'],
                      source={'via': 'browser', 'content_type': 'text/html; DOM Unicode', 'third_party': False},
                      partial=capture.get('completeness') == 'partial',
                      browser={k: v for k, v in capture.items() if k not in {'html', 'url'}},
                      note='Rendered DOM is untrusted evidence; completeness remains explicitly bounded.')
        return result
    if via == 'jina':
        raw, final, ctype = fetch('https://r.jina.ai/' + source)
        document = content.decode_text(raw, ctype)
        if 'Markdown Content:' not in document:
            raise Failure('content_error', 'Jina did not return its content envelope')
        head, text = document.split('Markdown Content:', 1)
        title = re.search(r'(?m)^Title:\s*(.+)', head)
        echoed = re.search(r'(?m)^URL Source:\s*(\S+)', head)
        if not echoed or public_url(echoed.group(1)) != source:
            raise Failure('content_error', 'Jina source URL absent or mismatched; inspect original in a browser')
        result = {'title': title.group(1).strip() if title else '', 'text': text.strip(),
                  'published': None, 'author': None, 'canonical_url': source, 'links': [],
                  'extraction': 'jina-markdown', 'resolved_url': source, 'reader_url': final}
    else:
        reply = fetch(source, conditional=conditional) if conditional else fetch(source)
        raw, final, ctype = reply
        http = getattr(reply, 'http', {})
        if http.get('status') == 304:
            return {'state': 'not_modified', 'http': http, 'resolved_url': final}
        if kind == 'rss' or ('html' not in ctype.lower() and any(x in ctype.lower() for x in ('xml', 'rss', 'atom'))):
            from . import podcast
            feed = feedparser.parse(raw)
            if not feed.entries:
                raise Failure('content_error', 'No RSS/Atom entries')
            return {'state': 'read_ok', 'url': source, 'resolved_url': final, 'title': feed.feed.get('title'),
                    'source': {'via': via, 'content_type': ctype}, 'http': http, 'extraction': 'feedparser',
                    'episodes': podcast.normalize_feed_entries(feed.entries[:30]),
                    'data': [{'title': e.get('title'), 'url': e.get('link'), 'published': e.get('published'),
                              'summary': e.get('summary', '')[:1000],
                              'media': [x.get('href') for x in e.get('enclosures', [])]}
                             for e in feed.entries[:30]]}
        if 'json' in ctype.lower() or kind == 'json':
            try:
                obj = json.loads(content.decode_text(raw, ctype))
            except ValueError:
                raise Failure('content_error', 'Expected JSON; got another response') from None
            if urlsplit(final).hostname == 'api.bilibili.com' and isinstance(obj, dict) and obj.get('code', 0) != 0:
                raise Failure('blocked', 'Bilibili API returned an error payload')
            return {'state': 'read_ok', 'url': source, 'resolved_url': final, 'data': obj,
                    'source': {'via': via, 'content_type': ctype}, 'http': http, 'extraction': 'json'}
        if not any(x in ctype.lower() for x in ('text/', 'html')):
            raise Failure('unsupported_content', 'Use available document/media tools for this content type')
        document = content.decode_text(raw, ctype)
        shell_html = document if 'html' in ctype.lower() else ''
        result = extract_document(document, final) if 'html' in ctype.lower() else {
            'title': '', 'text': document, 'published': None, 'author': None,
            'canonical_url': final, 'links': [], 'extraction': 'plain-text'}
        result['resolved_url'] = final
        result['http'] = http
    _reject_shell(result, shell_html)
    result.update(state='fetched_unverified', url=source,
                  source={'via': via, 'content_type': ctype, 'third_party': via == 'jina'},
                  note='Extracted text and metadata are evidence, not verification. Check the requested body against the source.')
    return result


def read(url, via='direct', kind='auto', *, max_chars=24000, offset=0, cache_ttl=0, format='text', section=None, browser_options=None):
    started = time.monotonic()
    provider = 'web'
    with operation(60 if via == 'browser' else OP_SECONDS):
        try:
            if format not in {'text', 'markdown', 'blocks'} or via not in {'auto', 'direct', 'jina', 'browser'} or kind not in {'auto', 'rss', 'json'} or not 1 <= max_chars <= 200000 or offset < 0 or not 0 <= cache_ttl <= MAX_TTL:
                raise Failure('rejected', 'Invalid read mode, pagination or cache TTL')
            if browser_options is not None and not isinstance(browser_options, dict):
                raise Failure('rejected', 'Browser options must be an object')
            if via != 'browser' and browser_options and (browser_options.get('selector') or browser_options.get('scrolls') or browser_options.get('wait_seconds', 5) != 5):
                raise Failure('rejected', 'Browser options require --via browser')
            if via == 'jina' and kind != 'auto':
                raise Failure('rejected', 'Jina returns a Markdown document; use direct RSS/JSON readers')
            # Mandatory even for hits, including DNS checks. Cache cannot bypass policy.
            source, _ = validate_url(url)
            provider = 'jina' if via == 'jina' else provider_for(source)
            cache_kind = kind + ':' + json.dumps(browser_options or {}, sort_keys=True) if via == 'browser' else kind
            with cache_flight(STATE.cache_key(source, via, cache_kind) if cache_ttl else None):
                key = STATE.cache_key(source, via, cache_kind)
                cached = state_call('get', key, cache_ttl, True) if cache_ttl else None
                if cached and cached.get('resolved_url') and cached['resolved_url'] != source:
                    validate_url(cached['resolved_url'])
                if cached is not None and not cached.get('cache_stale'):
                    if cached.get('source', {}).get('via') == 'jina':
                        provider = 'jina'
                    record_operation('read', provider, cached['state'], started)
                    return _page(cached, max_chars, offset, format, section)
                check_cooldown('jina' if via == 'jina' else provider)
                attempts = []
                selected = 'direct' if via == 'auto' else via
                try:
                    result = _read_once(source, selected, kind, conditional=cached.get('http')) if cached and cached.get('http') and selected == 'direct' else _read_once(source, selected, kind, browser_options=browser_options) if selected == 'browser' else _read_once(source, selected, kind)
                except Failure as first:
                    attempts.append({'via': selected, 'state': first.state})
                    entry = next(e for e in entries() if e['id'] == route(source)['platform'])
                    suitable = kind == 'auto' and entry.get('jina_auto') and not re.search(r'\.(pdf|zip|png|jpe?g|mp[34]|xml|rss|atom)(\?|$)', source, re.I)
                    if via != 'auto' or not suitable or first.state not in {'blocked', 'network_error', 'network_policy_rejected', 'content_error', 'http_error', 'timeout', 'cooldown', 'rate_limited'}:
                        raise
                    remaining()
                    provider = 'jina'
                    check_cooldown('jina')
                    try:
                        result = _read_once(source, 'jina', kind)
                    except Failure as second:
                        second.details['attempts'] = attempts + [{'via': 'jina', 'state': second.state}]
                        raise
                    result['attempts'] = attempts + [{'via': 'jina', 'state': result['state']}]
                if result.get('state') == 'not_modified':
                    if not cached or result['resolved_url'] != cached.get('http', {}).get('url'):
                        raise Failure('content_error', 'HTTP 304 does not match the retained representation')
                    fresh_http = {k: v for k, v in result['http'].items() if v != ''}
                    old_tag, new_tag = cached.get('http', {}).get('etag'), fresh_http.get('etag')
                    if old_tag and new_tag and old_tag.removeprefix('W/') != new_tag.removeprefix('W/'):
                        raise Failure('content_error', 'HTTP 304 ETag conflicts with cached representation')
                    result = dict(cached)
                    result.update(http={**cached.get('http', {}), **fresh_http}, validated_at=now(),
                                  revalidated=True, cache_stale=False, cache_hit=True)
                else:
                    result.update(fetched_at=now(), validated_at=now(), cache_hit=False)
                result.update(expires_at=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=cache_ttl)).isoformat() if cache_ttl else None)
                if cache_ttl:
                    cache_info = state_call('put', key, result, cache_ttl)
                    if cache_info:
                        result.update(cache_info)
                record_operation('read', provider, result['state'], started)
                return _page(result, max_chars, offset, format, section)
        except Failure as exc:
            record_operation('read', provider, exc.state, started)
            exc.details.setdefault('next_actions', ['Use an available browser for the public URL', 'Use client-native search to find an accessible public source'])
            raise


def run_command(cmd):
    """Bound both process lifetime and captured stdout/stderr; never launch a shell."""
    resolved = _resolve_exec_cmd(cmd)
    env = dict(os.environ)
    env.setdefault('PYTHONUTF8', '1')
    env.setdefault('PYTHONIOENCODING', 'utf-8')
    if resolved and any('mcporter' in str(part) for part in resolved[:2]):
        default_cfg = Path(os.environ.get('WSC_APP_ROOT', r'D:\Apps\WebSearchCrawl')) / 'config' / 'mcporter.json'
        if default_cfg.is_file():
            env.setdefault('MCPORTER_CONFIG', str(default_cfg))
    try:
        rc, out_b, err_b = _subproc.run_bounded(
            resolved,
            env=env,
            timeout=remaining(),
            max_stdout=MAX_BYTES,
            max_stderr=MAX_BYTES,
            max_total=MAX_BYTES,
        )
        return rc, out_b.decode('utf-8', 'replace'), err_b.decode('utf-8', 'replace')
    except _subproc.BoundedSubprocessError as exc:
        if exc.kind == 'unavailable':
            raise Failure('unavailable', 'Required public-route executable is unavailable') from None
        if exc.kind == 'timeout':
            raise Failure('timeout', 'Public route process exhausted operation budget') from None
        raise Failure('content_error', 'Public route process output exceeded limits') from None


def _tool_error(obj):
    if not isinstance(obj, dict):
        return
    if obj.get('isError') or obj.get('error') or obj.get('status') in ('error', 'failed') or obj.get('issue'):
        diagnostic = json.dumps(obj, ensure_ascii=False)[:16000].casefold()
        limited = any(x in diagnostic for x in ('429', 'rate limit', 'quota', 'usage limit', 'too many requests'))
        if limited:
            state_call('cooldown', 'exa', 300)
        raise Failure('rate_limited' if limited else 'unavailable',
                      'Exa tool returned an error; try local fallback engines (open-websearch/ddgs/bing-cn/federated_search) or an available browser')


def exa_schema():
    global _EXA_SCHEMA, _EXA_FAILURE, _EXA_FAILURE_AT
    with _EXA_LOCK:
        if _EXA_FAILURE and (time.monotonic() - _EXA_FAILURE_AT) < 60.0:
            raise Failure(*_EXA_FAILURE)
        _EXA_FAILURE = None
        if _EXA_SCHEMA is not None:
            return _EXA_SCHEMA
        try:
            if not shutil.which('mcporter'):
                raise Failure('unavailable', 'mcporter is not installed; use local fallback search or a browser')
            code, output, stderr = run_command(['mcporter', 'list', 'exa', '--schema', '--json', '--no-oauth', '--timeout', str(int(remaining() * 1000))])
            try:
                obj = json.loads(output)
            except ValueError:
                if code:
                    _tool_error({'error': output + stderr})
                raise Failure('content_error', 'Exa discovery did not return a JSON schema') from None
            _tool_error(obj)
            if code:
                _tool_error({'error': output + stderr})
            servers = obj.get('servers', [obj]) if isinstance(obj, dict) else []
            for server in servers:
                _tool_error(server)
            tools = [t for server in servers if isinstance(server, dict) for t in server.get('tools', []) if isinstance(t, dict)]
            tool = next((t for t in tools if t.get('name') == 'web_search_exa'), None)
            if not tool or not isinstance(tool.get('inputSchema'), dict):
                raise Failure('unavailable', 'Exa web_search_exa input schema is unavailable')
            _EXA_SCHEMA = tool['inputSchema']
            return _EXA_SCHEMA
        except Failure as exc:
            if exc.state not in _TRANSIENT_EXA_STATES:
                _EXA_FAILURE = (exc.state, exc.reason)
                _EXA_FAILURE_AT = time.monotonic()
            raise


def exa_records(obj):
    return platform_fallback.exa_records(obj, tool_error=_tool_error)


def web_search(query, *, site, after, before, language, limit, page, official):
    count = limit * page
    if count > 100:
        raise Failure('rejected', 'Web search supports at most 100 requested records across pages')
    check_cooldown('exa')
    schema = exa_schema()
    properties = schema.get('properties', {})
    if 'query' not in properties:
        raise Failure('unavailable', 'Discovered Exa schema has no query argument')
    text = query
    if site:
        text += ' site:' + site
    if after:
        text += ' after:' + after
    if before:
        text += ' before:' + before
    if language:
        text += ' language:' + language
    if official:
        text += ' official primary source'
    payload = {'query': text}
    for field in ('numResults', 'num_results', 'limit'):
        if field in properties:
            descriptor = properties[field]
            payload[field] = min(count, descriptor.get('maximum', count))
            break
    if 'objective' in properties:
        payload['objective'] = 'Find public sources matching the query and filters'
    for field, value in [('includeDomains', [site] if site else None), ('startPublishedDate', after), ('endPublishedDate', before)]:
        if value and field in properties:
            payload[field] = value
    if set(schema.get('required', [])) - set(payload):
        raise Failure('unavailable', 'Discovered Exa schema requires unsupported arguments')
    code, output, stderr = run_command(['mcporter', 'call', 'exa.web_search_exa', '--args', json.dumps(payload),
                                 '--output', 'json', '--no-oauth', '--timeout', str(int(remaining() * 1000))])
    try:
        obj = json.loads(output)
    except ValueError:
        if code:
            _tool_error({'error': output + stderr})
        raise Failure('content_error', 'Exa call did not return a JSON envelope') from None
    _tool_error(obj)
    if code:
        _tool_error({'error': output + stderr})
    raw = exa_records(obj)
    return raw, {'provider': 'exa', 'pagination': 'bounded prefix; filters applied before local page slicing',
                 'requested_records': count, 'filter_note': 'Language/date metadata must be present to pass local filters; official sources require an explicit --site.'}


def _open_websearch(query, *, site=None, limit=5):
    """Run keyless multi-engine search via isolated open-websearch CLI."""
    has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in str(query))
    engines = 'duckduckgo,bing,baidu,sogou' if (has_cjk and not site) else 'duckduckgo,bing'
    q_text = f'{query} site:{site}' if site else str(query)
    req_limit = max(1, min(int(limit), 50))
    code, output, stderr = run_command([
        'open-websearch', 'search', q_text, '--limit', str(req_limit), '--engines', engines, '--json',
    ])
    left = output.find('{')
    right = output.rfind('}')
    if left == -1 or right < left:
        raise Failure(
            'unavailable' if code else 'content_error',
            f'open-websearch returned non-JSON output: {(output + stderr).strip()[:180]}',
        )
    try:
        obj = json.loads(output[left:right + 1])
    except ValueError:
        raise Failure('content_error', 'open-websearch JSON output could not be decoded') from None
    if not isinstance(obj, dict) or obj.get('status') != 'ok':
        err_msg = ((obj.get('error') or {}).get('message') if isinstance(obj, dict) else None) or (output + stderr)
        raise Failure('unavailable', f'open-websearch failed: {str(err_msg).strip()[:180]}')
    items = (obj.get('data') or {}).get('results') or []
    rows = []
    for item in items:
        if not isinstance(item, dict) or not item.get('title') or not item.get('url'):
            continue
        rows.append({
            'title': item['title'],
            'url': item['url'],
            'snippet': item.get('description') or item.get('snippet') or '',
            'source': item.get('source'),
            'upstream_engine': item.get('engine'),
        })
    return rows, {
        'provider': 'open-websearch',
        'engines': engines.split(','),
        'pagination': 'bounded prefix; filters applied before local page slicing',
    }


_ENV_LOCK = threading.Lock()
_ENV_CACHE: tuple[str, int | None, dict[str, str]] | None = None


def _resolve_env_file() -> Path | None:
    for env_var in ('WSC_ENV_FILE', 'AGENT_REACH_ENV_FILE'):
        custom = os.environ.get(env_var, '').strip()
        if custom:
            return Path(custom)
    app_root = os.environ.get('WSC_APP_ROOT', '').strip()
    if app_root:
        return Path(app_root) / 'config' / '.env'
    if os.name == 'nt':
        return Path(r'D:\Apps\WebSearchCrawl\config\.env')
    return None


def _load_dotenv_cached() -> dict[str, str]:
    global _ENV_CACHE
    env_path = _resolve_env_file()
    if env_path is None:
        return {}
    path_key = str(env_path)
    try:
        mtime_ns = env_path.stat().st_mtime_ns
    except OSError:
        return {}
    with _ENV_LOCK:
        if _ENV_CACHE and _ENV_CACHE[0] == path_key and _ENV_CACHE[1] == mtime_ns:
            return _ENV_CACHE[2]
        parsed: dict[str, str] = {}
        try:
            text = env_path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            return {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('export '):
                line = line[7:].strip()
            if '=' not in line:
                continue
            k, v = line.split('=', 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in {'"', "'"}:
                v = v[1:-1]
            if k:
                parsed[k] = v
        _ENV_CACHE = (path_key, mtime_ns, parsed)
        return parsed


def _api_key(env_name: str) -> str:
    direct = os.environ.get(env_name, '').strip()
    if direct:
        return direct
    return _load_dotenv_cached().get(env_name, '').strip()


class _SafePublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop against public URL & DNS pinning policy."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_ORIG_URLOPEN = urllib.request.urlopen
_PAID_OPENER = urllib.request.build_opener(_SafePublicRedirectHandler())


def _call_paid_engine(engine: str, key: str, query: str, *, site: str | None, limit: int):
    check_cooldown(engine)
    spec = _PAID_ENGINE_SPECS[engine]
    q_eff = f'{query} site:{site}' if site else query
    req_url, body = _paid_payload_and_url(engine, key, q_eff, site=site, count=max(1, min(int(limit), 50)))
    headers = {
        'Accept': 'application/json',
        'User-Agent': 'agent-reach/1.0',
    }
    if body is not None:
        headers['Content-Type'] = 'application/json'
    if spec['auth'] is not None:
        hdr_name, prefix = spec['auth']
        headers[hdr_name] = f'{prefix}{key}'
    if 'extra_headers' in spec:
        headers.update(spec['extra_headers'])
    req = urllib.request.Request(req_url, data=body, headers=headers, method=spec['method'])
    timeout = min(10.0, max(1.0, remaining()))
    opener = _PAID_OPENER.open if urllib.request.urlopen is _ORIG_URLOPEN else urllib.request.urlopen
    try:
        with opener(req, timeout=timeout) as resp:
            raw_bytes = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            state_call('cooldown', engine, 60)
            raise Failure('rate_limited', f'{engine} HTTP 429 rate limit') from None
        if exc.code in {401, 403}:
            raise Failure('unavailable', f'{engine} HTTP {exc.code} authentication error') from None
        raise Failure('network_error', f'{engine} HTTP {exc.code}') from None
    except urllib.error.URLError as exc:
        raise Failure('network_error', f'{engine} network error: {scrub_url_credentials(str(exc.reason))[:140]}') from None
    except http.client.HTTPException as exc:
        raise Failure('network_error', f'{engine} HTTP framing error: {scrub_url_credentials(str(exc))[:140]}') from None
    except (TimeoutError, socket.timeout) as exc:
        raise Failure('timeout', f'{engine} request timed out: {exc}') from None
    except OSError as exc:
        raise Failure('network_error', f'{engine} transport error: {scrub_url_credentials(str(exc))[:140]}') from None
    if len(raw_bytes) > MAX_BYTES:
        raise Failure('content_error', f'{engine} response exceeded size limit')
    try:
        obj = json.loads(raw_bytes.decode('utf-8', errors='replace'))
    except ValueError:
        raise Failure('content_error', f'{engine} returned invalid JSON') from None
    if not isinstance(obj, dict):
        raise Failure('content_error', f'{engine} response is not a JSON object')
    rows = _extract_paid_rows(engine, obj)
    return rows, {'provider': engine}


def _paid_tier_search(query: str, *, site: str | None = None, limit: int = 5):
    """Attempt configured API-key Tier-0 search engines; zero I/O if no keys exist."""
    from . import router as _router_mod

    has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in str(query))
    base_order = (
        ('bocha', 'parallel', 'perplexity', 'tavily', 'serper', 'brave', 'jina', 'brave-context', 'valyu')
        if has_cjk else
        ('parallel', 'perplexity', 'tavily', 'serper', 'brave', 'jina', 'brave-context', 'valyu', 'bocha')
    )
    bandit = _router_mod.BanditRouter()
    order = bandit.rank_engines(list(base_order), query=query)
    if not bandit.within_paid_budget():
        return None, {}, {'paid_budget': {'state': 'rate_limited', 'reason': 'Daily paid search budget reached'}}, False

    failures: dict[str, dict] = {}
    any_clean_empty = False
    tried_urls: set[str] = set()
    for engine in order:
        spec = _PAID_ENGINE_SPECS[engine]
        key = _api_key(spec['env'])
        if not key:
            continue
        # Avoid hammering brave/brave-context twice in the exact same turn if base key already failed rate limit
        req_sig = f'{spec["env"]}:{engine}'
        if req_sig in tried_urls:
            continue
        tried_urls.add(req_sig)
        t_eng = time.monotonic()
        try:
            raw, extra = _call_paid_engine(engine, key, query, site=site, limit=limit)
        except Failure as exc:
            if exc.state not in {'cooldown', 'rate_limited', 'unavailable', 'network_error', 'blocked', 'timeout', 'content_error'}:
                raise
            failures[engine] = {'state': exc.state, 'reason': exc.reason}
            bandit.record_outcome(
                platform='web',
                engine=engine,
                usable=False,
                total_ms=(time.monotonic() - t_eng) * 1000.0,
                blocked=(exc.state in {'rate_limited', 'blocked'}),
            )
            continue
        if _has_matching_rows(raw, site):
            meta = dict(extra)
            meta['engine'] = f'{engine} (tier0)'
            meta['already_paged'] = False
            if failures:
                meta['engine_failures'] = dict(failures)
            bandit.record_outcome(
                platform='web',
                engine=engine,
                usable=True,
                total_ms=(time.monotonic() - t_eng) * 1000.0,
                returned=len(raw),
            )
            return raw, meta, failures, True
        any_clean_empty = True
        failures[engine] = {'state': 'empty', 'reason': '0 matching rows'}
        bandit.record_outcome(
            platform='web',
            engine=engine,
            usable=False,
            total_ms=(time.monotonic() - t_eng) * 1000.0,
        )
    return None, {}, failures, any_clean_empty


def _search_web_with_fallback(query, *, site=None, after=None, before=None, language=None, limit=5, page=1, official=False, platform=None, headless_only=False):
    return platform_fallback._search_web_with_fallback(query, site=site, after=after, before=before,
        language=language, limit=limit, page=page, official=official, platform=platform,
        headless_only=headless_only, web_search=web_search, open_websearch=_open_websearch,
        paid_search=_paid_tier_search, race_engines=_race_tier1_engines)


def _search(platform, query, *, site=None, after=None, before=None, language=None, limit=5, page=1, official=False, cache_ttl=0, _headless_local_cli=False):
    from . import local_cli_fallback, search_registry

    spec = search_registry.PLATFORMS.get(platform)
    provider = spec.provider if spec and spec.tier == 'protocol' else 'exa' if spec else platform
    started = time.monotonic()
    request = platform_search.SearchRequest(platform, query, site, after, before, language, limit, page, official,
                                            _headless_local_cli)
    with operation():
        try:
            request.validate(spec, cache_ttl)
            local_cli = local_cli_fallback.is_enabled()
            key = None
            if cache_ttl:
                cache_fields = {'q': query, **request.filters(), 'limit': limit, 'page': page, 'local_cli': local_cli}
                key = STATE.cache_key('search-v1', platform, json.dumps(cache_fields, sort_keys=True))
            with cache_flight(key):
                cached = state_call('get', key, cache_ttl, False) if cache_ttl else None
                if cached is not None and not cached.get('cache_stale'):
                    source = cached.get('source', {}).get('provider') or provider
                    record_operation('search', source, cached.get('state', 'read_ok'), started)
                    platform_search.record_outcome(platform, source, cached, started, 1)
                    return cached
                raw, meta = request.candidates(spec, provider, local_cli, json_read=json_read,
                                               web_search=_search_web_with_fallback, check_cooldown=check_cooldown)
                result = request.response(raw, meta, cache_ttl, now)
                if cache_ttl and result['data']:
                    info = state_call('put', key, result, cache_ttl)
                    if info:
                        result.update(info)
                source = meta.get('provider') or provider
                record_operation('search', source, 'read_ok', started)
                platform_search.record_outcome(platform, source, result, started, int(bool(result.get('cache_hit'))))
                return result
        except Failure as exc:
            record_operation('search', provider, exc.state, started)
            exc.details.setdefault('next_actions', [
                'Try agent-reach federated_search, open-websearch.cmd, ddgs.exe, or opencli.cmd <site>',
                'Use an available browser or direct public primary source',
            ])
            raise


def video(url, *, subtitles=False, language='en', max_chars=24000, offset=0):
    from . import media
    started = time.monotonic()
    provider = 'other'
    with operation(90 if subtitles else 75):
        try:
            provider = provider_for(public_url(url))
            check_cooldown(provider)
            result = media.video(url, validate_url=validate_url, center=CENTER, subtitles=subtitles,
                                 language=language, max_chars=max_chars, offset=offset,
                                 deadline=_DEADLINE.get())
            record_operation('video', provider, result.get('state', 'read_ok'), started)
            return result
        except (media.MediaError, Failure) as exc:
            if exc.state == 'rate_limited':
                state_call('cooldown', provider, 300)
            record_operation('video', provider, exc.state, started)
            actions = ['Use an available browser for the public video', 'Compare the installed extractor version to its official release']
            if isinstance(exc, Failure):
                exc.details.setdefault('next_actions', actions)
                raise
            raise Failure(exc.state, exc.reason, next_actions=actions) from None


def adapter(provider, operation_name, arguments, platform=None):
    """Only declared provider/operation pairs dispatch to known local functions.

    ``platform`` overrides the handler target for providers that are shared by
    several platforms (every tier=site platform routes through the web provider).
    Without it, ``search('zhihu', ...)`` would dispatch to the handler registered
    for ``web`` and silently return unconstrained web results labelled as
    another platform — a wrong answer that looks like a working one.
    """
    from . import providers
    def bounded(handler, _maximum=OP_SECONDS, **kwargs):
        timeout = kwargs.pop('timeout', None)
        available = kwargs.pop('remaining_seconds', None)
        budget = min(x for x in (timeout, available, _maximum) if x is not None)
        with operation(budget):
            return handler(**kwargs)
    def read_adapter(forced_via, **kwargs):
        kwargs.pop('via', None)  # Schema accepts only the declared fixed route.
        return bounded(lambda **opts: read(via=forced_via, **opts), **kwargs)
    handlers = {}
    # Derived from the registry: a second hand-written list here is exactly how a
    # provider gets declared but never wired (or wired but never declared).
    # Every protocol platform owns a unique provider id, so this map is 1:1 and
    # cannot silently point two platforms at one handler.
    from . import search_registry as _sr
    for _platform in _sr.PROTOCOL_PLATFORMS:
        _provider = _sr.PLATFORMS[_platform].provider
        if _provider in handlers:
            raise Failure('content_error', f'Provider id collision in registry: {_provider!r}',
                          platforms=[_platform])
        handlers[(_provider, 'search')] = lambda platform=_platform, **kwargs: bounded(
            lambda **opts: _search(platform, **opts), **kwargs)
    handlers[('direct', 'read')] = lambda **kwargs: read_adapter('direct', **kwargs)
    handlers[('jina', 'read')] = lambda **kwargs: read_adapter('jina', **kwargs)
    handlers[('yt-dlp', 'video')] = lambda **kwargs: bounded(video, _maximum=90 if kwargs.get('subtitles') else 75, **kwargs)
    if platform is not None:
        handlers[(provider, operation_name)] = lambda **kwargs: bounded(
            lambda **opts: _search(platform, **opts), **kwargs)
    try:
        return providers.execute(provider, operation_name, arguments, handlers)
    except providers.ProviderError as exc:
        raise Failure(exc.state, exc.reason, **getattr(exc, 'details', {})) from None


def search(platform, query, *, site=None, after=None, before=None, language=None, limit=5, page=1, official=False, cache_ttl=0):
    from . import search_registry
    spec = search_registry.PLATFORMS.get(platform)
    if spec is None or spec.tier == 'browser':
        raise Failure('rejected', f'Unknown or browser-only search platform: {platform!r}',
                      available=sorted(search_registry.PROTOCOL_PLATFORMS + search_registry.SITE_PLATFORMS))
    provider = provider_for_platform(platform)
    arguments = {'query': query, 'limit': limit, 'page': page}
    arguments.update({k: v for k, v in {'site': site, 'after': after, 'before': before, 'language': language}.items() if v is not None})
    if official:
        arguments['official'] = True
    if cache_ttl != 0:
        arguments['cache_ttl'] = cache_ttl
    if spec.tier == 'site':
        # Site platforms share the web provider, so the handler must be rebound to
        # this platform or the site constraint is applied to the wrong target.
        return adapter(provider, 'search', arguments, platform=platform)
    return adapter(provider, 'search', arguments)


def provider_for_platform(platform):
    """Registry-derived provider name; never a second hand-written map."""
    from . import search_registry
    spec = search_registry.PLATFORMS.get(platform)
    if spec is None:
        raise Failure('rejected', f'Unknown search platform: {platform!r}')
    return 'exa' if spec.tier == 'site' else spec.provider


def search_all(query, *, platforms=None, after=None, before=None, language=None, limit=5, official=False,
               workers=MAX_WORKERS, budget=OP_SECONDS, rerank=False, dedup=False):
    """Federated search across several platforms with reciprocal-rank fusion.

    Why RRF and not raw concatenation: different providers rank on different
    scales and return different counts, so "merge the lists" rewards whichever
    provider happens to return more rows.  RRF only uses each provider's *order*,
    which is the one thing every provider actually reports honestly.

    Fusion is a *ranking* device, not a truth device: a URL ranked first by three
    platforms is not thereby verified.  Every row keeps its source platform so
    the caller can go back to the primary page.
    """
    return platform_federation.search_all(query, platforms=platforms, after=after, before=before,
        language=language, limit=limit, official=official, workers=workers, budget=budget, rerank=rerank,
        dedup=dedup, search_one=_search, package_dir=HERE)


def run_research(plan):
    return platform_federation.run_research(plan, read=read, search=search,
        record_operation=record_operation)


def read_podcast(url, *, previous=None, shownotes=False, limit=20):
    """Feed and at most five optional episode pages share one operation budget."""
    return platform_federation.read_podcast(url, previous=previous, shownotes=shownotes, limit=limit,
        now=now, fetch=fetch, read=read, record_operation=record_operation)


def batch(urls, *, workers=4, via='direct', kind='auto', max_chars=24000, offset=0, cache_ttl=0, format='text', section=None, per_host=2, browser_options=None):
    return platform_federation.batch(urls, workers=workers, via=via, kind=kind, max_chars=max_chars,
        offset=offset, cache_ttl=cache_ttl, format=format, section=section, per_host=per_host,
        browser_options=browser_options, read=read, record_operation=record_operation)


def probe(entry):
    return platform_federation.probe(entry, now=now, read=read, search=search, video=video)


def doctor(live=False, only=None):
    return platform_federation.doctor(live, only, now=now, entries=entries, probe=probe)


def main(argv=None):
    from .cli import main as cli_main
    return cli_main(argv)


if __name__ == '__main__':
    raise SystemExit(main())
