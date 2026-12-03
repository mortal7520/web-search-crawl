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
OP_SECONDS = 30
MAX_WORKERS = 4
MAX_BATCH = 32
_DEADLINE = contextvars.ContextVar('public_operation_deadline', default=None)
_DNS_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)
_EXA_LOCK = threading.Lock()
_EXA_SCHEMA = None
_EXA_FAILURE = None
_EXA_FAILURE_AT = 0.0
_TRANSIENT_EXA_STATES = frozenset({'cooldown', 'rate_limited', 'timeout', 'network_error'})
_HOST_LIMITER = contextvars.ContextVar('batch_host_limiter', default=None)
_READ_LOCKS = {}
_READ_LOCK_GUARD = threading.Lock()
STATE = State()


class Fetched(tuple):
    def __new__(cls, body, url, content_type, metadata):
        result = super().__new__(cls, (body, url, content_type))
        result.http = metadata
        return result


class HostLimiter:
    def __init__(self, limit=2):
        self.limit, self.lock, self.slots = limit, threading.Lock(), {}

    @contextlib.contextmanager
    def acquire(self, host):
        with self.lock:
            slot = self.slots.setdefault(host, threading.BoundedSemaphore(self.limit))
        if not slot.acquire(timeout=remaining()):
            raise Failure('timeout', 'Site queue exhausted batch budget')
        try:
            yield
        finally:
            slot.release()


@contextlib.contextmanager
def cache_flight(key):
    if not key:
        yield
        return
    with _READ_LOCK_GUARD:
        if key not in _READ_LOCKS and len(_READ_LOCKS) >= 64:
            raise Failure('unavailable', 'Concurrent cache coordination capacity exhausted')
        lock, users = _READ_LOCKS.get(key, (threading.Lock(), 0))
        _READ_LOCKS[key] = lock, users + 1
    acquired = False
    try:
        acquired = lock.acquire(timeout=remaining())
        if not acquired:
            raise Failure('timeout', 'Cache queue exhausted operation budget')
        yield
    finally:
        if acquired:
            lock.release()
        with _READ_LOCK_GUARD:
            current, users = _READ_LOCKS[key]
            if users == 1:
                del _READ_LOCKS[key]
            else:
                _READ_LOCKS[key] = current, users - 1


class Failure(Exception):
    def __init__(self, state, reason, **details):
        self.state, self.reason, self.details = state, reason, details
        super().__init__(reason)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


@contextlib.contextmanager
def operation(seconds=OP_SECONDS):
    existing = _DEADLINE.get()
    deadline = time.monotonic() + seconds
    token = _DEADLINE.set(min(existing, deadline) if existing is not None else deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining():
    deadline = _DEADLINE.get()
    value = OP_SECONDS if deadline is None else deadline - time.monotonic()
    if value <= 0:
        raise Failure('timeout', 'Total operation time budget exhausted')
    return value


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


def public_url(url):
    try:
        if len(str(url)) > 8192:
            raise ValueError()
        source = normalize_public_http_url(url)
        p = urlsplit(source)
        if p.port not in (None, 80, 443):
            raise ValueError()
        host = p.hostname.lower().rstrip('.').encode('idna').decode('ascii')
        if not re.fullmatch(r'[a-z0-9.-]+|[a-f0-9:]+', host):
            raise ValueError()
        keys = [k for k, _ in parse_qsl(p.query, keep_blank_values=True)]
        if any(re.search(r'(^|[_-])(token|secret|password|signature|api[_-]?key|key|auth|authorization|credential|session|cookie)($|[_-])|^x-amz-|^x-goog-', k, re.I) for k in keys):
            raise Failure('rejected', 'Credential-like URL query: use the authorized private client')
        authority = f'[{host}]' if ':' in host else host
        port = p.port
        if port and port != (443 if p.scheme.lower() == 'https' else 80):
            authority += f':{port}'
        return urlunsplit((p.scheme.lower(), authority, p.path or '/', p.query, ''))
    except (ValueError, UnicodeError, AttributeError):
        raise Failure('rejected', 'Only credential-free public HTTP(S) URLs on standard ports are accepted') from None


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


_SHELL_TITLE = re.compile(r'(?:just a moment|attention required|security verification|captcha|access denied|'
                          r'sign in(?: to continue)?|log ?in|checking your browser|环境异常|安全验证|访问受限|'
                          r'人机验证|请完成验证|当前内容无法展示)(?:\s*[|—-]\s*cloudflare)?', re.I)
_SHELL_INSTRUCTION = re.compile(r'(?:'
    r'(?:please )?(?:verify|confirm) (?:that )?you are (?:a )?human(?: to continue)?|'
    r'(?:please )?complete (?:the )?(?:security verification|captcha)(?: to continue)?|'
    r'(?:please )?sign in to continue|access denied|'
    r'checking your browser(?: before (?:accessing|continuing)(?: .*)?)?|'
    r'checking (?:if )?the site connection is secure|'
    r'登录后查看更多|环境异常|安全验证|访问受限|人机验证|请完成验证|当前内容无法展示)', re.I)
_SHELL_BOILERPLATE = re.compile(r'(?:please wait|just a moment|attention required|'
                              r'ray id:\s*[a-f0-9]+|performance (?:and|&) security by cloudflare)', re.I)
_JS_INSTRUCTION = re.compile(r'(?:(?:please |you need to )?enable javascript(?: and cookies)?'
                             r'(?: to (?:continue|run(?: this app)?))?|(?:this )?app requires javascript(?: to run)?)', re.I)


class _ShellEvidence(HTMLParser):
    """Inspect active challenge/login controls, ignoring embedded code examples."""
    def __init__(self):
        super().__init__()
        self.stack = []
        self.ignored = False
        self.in_form = False
        self.controls = set()

    def handle_starttag(self, tag, attrs):
        inert = tag in {'pre', 'code', 'template', 'textarea'}
        if not self.ignored and not inert:
            attrs = {k: v or '' for k, v in attrs}
            markers = (attrs.get('id', '') + ' ' + attrs.get('class', '')).split()
            if any(re.fullmatch(r'g-recaptcha|h-captcha|cf-challenge|cf-chl-.+|challenge-form|captcha-(?:box|container)|js_verify', x, re.I) for x in markers):
                self.controls.add('challenge_control')
            if tag == 'input' and attrs.get('name') in {'cf-turnstile-response', 'g-recaptcha-response', 'h-captcha-response'}:
                self.controls.add('challenge_control')
            if tag == 'input' and attrs.get('type', '').lower() == 'password' and self.in_form:
                self.controls.add('password_form')
            if tag in {'script', 'iframe'}:
                with contextlib.suppress(ValueError):
                    target = urlsplit(attrs.get('src', ''))
                    host = target.hostname or ''
                    if (target.path.startswith('/cdn-cgi/challenge-platform/') or
                            host == 'challenges.cloudflare.com' or
                            (host in {'www.google.com', 'www.recaptcha.net', 'www.gstatic.com'} and target.path.startswith('/recaptcha/')) or
                            host == 'hcaptcha.com' or host.endswith('.hcaptcha.com')):
                        self.controls.add('challenge_resource')
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append((tag, self.ignored, self.in_form))
            self.ignored = self.ignored or inert
            self.in_form = self.in_form or tag == 'form'

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                _, self.ignored, self.in_form = self.stack[index]
                del self.stack[index:]
                break


def _reject_shell(result, document=''):
    title = str(result.get('title') or '').strip().strip('.!。！')
    text = str(result.get('text') or '').strip()
    # Entire instruction sentences must dominate the body. A title, metadata or
    # a phrase inside article prose is never enough to classify a verification shell.
    parts = [x.strip().lstrip('#* -').strip() for x in re.split(r'[\n.!?。！？]+', text) if x.strip()]
    instructions = [x for x in parts if _SHELL_INSTRUCTION.fullmatch(x)]
    shell_chars = sum(len(x) for x in parts if _SHELL_INSTRUCTION.fullmatch(x) or _SHELL_BOILERPLATE.fullmatch(x) or x.casefold() == title.casefold())
    total_chars = sum(len(x) for x in parts)
    dominated = bool(instructions) and shell_chars >= .8 * total_chars
    evidence = _ShellEvidence()
    if document:
        evidence.feed(document)
        evidence.close()
    title_only = bool(parts) and all(x.casefold() == title.casefold() for x in parts)
    if (dominated and (_SHELL_TITLE.fullmatch(title) or evidence.controls)) or (evidence.controls and (not text or title_only)):
        raise Failure('blocked', 'Login/challenge/error shell; not target content',
                      shell_evidence=sorted(evidence.controls or {'challenge_title_and_instruction_body'}))
    js_chars = sum(len(x) for x in parts if _JS_INSTRUCTION.fullmatch(x))
    if not text or (js_chars and js_chars >= .8 * total_chars):
        raise Failure('content_error', 'No readable body or JavaScript shell; use an available browser')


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


def _page(result, max_chars, offset, format='text', section=None):
    result = dict(result)
    if 'text' not in result:
        if format != 'text' or section:
            raise Failure('rejected', 'Structured pagination requires a text document')
        return result
    plain = result['text']
    if format == 'blocks' and 'blocks' not in result:
        raise Failure('rejected', 'This extractor has no structural blocks; choose text or Markdown')
    representation = result.get('markdown', plain) if format == 'markdown' else plain
    base, end = 0, len(representation)
    if section:
        selected = next((x for x in result.get('sections', []) if x.get('id') == section), None)
        if selected is None:
            raise Failure('rejected', 'Unknown section ID; read document sections first')
        prefix = 'markdown_' if format == 'markdown' else 'char_'
        if prefix + 'start' not in selected or prefix + 'end' not in selected:
            raise Failure('rejected', 'Section offsets are unavailable for this representation')
        base, end = selected[prefix + 'start'], selected[prefix + 'end']
        result['selected_section'] = selected
    view = representation[base:end]
    stop = min(len(view), offset + max_chars)
    result.update(text=view[offset:stop], format=format, offset_unit='unicode_codepoints',
                  total_chars=len(view), offset=offset,
                  next_offset=stop if stop < len(view) else None,
                  truncated=offset > 0 or stop < len(view),
                  content_hash=result.get('content_hash') or hashlib.sha256(plain.encode()).hexdigest())
    result.pop('markdown', None)
    if format == 'markdown':
        result['markdown'] = result['text']
        result.pop('blocks', None)  # Block offsets refer to canonical text, not Markdown.
    else:
        first, last = base + offset, base + stop
        result['content_range'] = {'start': first, 'end': last, 'unit': 'unicode_codepoints'}
        blocks = []
        for block in result.get('blocks', []):
            left, right = block.get('char_start'), block.get('char_end')
            if not isinstance(left, int) or not isinstance(right, int) or left >= last or right <= first:
                continue
            clipped = dict(block)
            if left < first or right > last:
                clipped = {k: v for k, v in clipped.items() if k not in {'rows', 'cells', 'table', 'grid', 'markdown', 'links'}}
                clipped.update(text=plain[max(left, first):min(right, last)], partial=True,
                               visible_char_start=max(left, first), visible_char_end=min(right, last))
            blocks.append(clipped)
        if 'blocks' in result:
            result['blocks'] = blocks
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


def remaining_safe():
    return max(0, (_DEADLINE.get() or time.monotonic() + OP_SECONDS) - time.monotonic())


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
    _tool_error(obj)
    if isinstance(obj, list):
        if any(not isinstance(x, dict) for x in obj):
            raise Failure('content_error', 'Exa result list schema mismatch')
        for row in obj:
            _tool_error(row)
        return obj
    if not isinstance(obj, dict):
        raise Failure('content_error', 'Exa result envelope schema mismatch')
    for key in ('structuredContent', 'results', 'data'):
        if key in obj:
            return exa_records(obj[key])
    blocks = obj.get('content')
    if not isinstance(blocks, list):
        raise Failure('content_error', 'Exa results or text content absent')
    rows = []
    for block in blocks:
        _tool_error(block)
        if not isinstance(block, dict) or block.get('type') != 'text':
            continue
        text = block.get('text', '').strip()
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        if decoded is not None:
            rows.extend(exa_records(decoded))
            continue
        # Exa's public MCP commonly returns Title / URL / Published Date / Text blocks.
        if re.match(r'(?is)^(error|failed|rate.limit|quota|too many requests|unauthorized|forbidden)\b', text) or ('Title:' not in text and re.search(r'(?i)hit .*rate.?limit|quota (?:exceeded|exhausted)|usage limit|too many requests', text)):
            _tool_error({'error': text})
        sections = re.split(r'(?m)(?=^Title:\s*)', text)
        for section in sections:
            title = re.search(r'(?m)^Title:\s*(.+)', section)
            url = re.search(r'(?m)^URL:\s*(https?://\S+)', section)
            if title and url:
                published = re.search(r'(?m)^Published Date:\s*(.+)', section)
                excerpt = re.search(r'(?s)(?:\nText:|\nContent:)\s*(.*)', section)
                rows.append({'title': title.group(1), 'url': url.group(1),
                             'published': published.group(1) if published else None,
                             'text': excerpt.group(1)[:2000] if excerpt else ''})
    if not rows and not any(re.search(r'(?i)no (?:search )?results (?:found|returned)', str(b.get('text', ''))) for b in blocks if isinstance(b, dict)):
        raise Failure('content_error', 'Exa text does not contain recognizable search records')
    return rows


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


def _has_matching_rows(raw, site=None, extra_domains=()):
    """Return True if raw contains at least one public row matching optional site/extra_domains."""
    if not raw:
        return False
    allowed = tuple({str(d).lower().lstrip('.') for d in (site, *extra_domains) if d})
    for rec in raw:
        if not isinstance(rec, dict):
            continue
        title = str(rec.get('title') or rec.get('full_name') or '').strip()
        url = rec.get('url') or rec.get('html_url')
        if not title or not url:
            continue
        try:
            clean_url = public_url(str(url))
        except Failure:
            continue
        if not allowed:
            return True
        host = (urlsplit(clean_url).hostname or '').lower()
        if any(host == dom or host.endswith('.' + dom) for dom in allowed):
            return True
    return False


_ENV_LOCK = threading.Lock()
_ENV_CACHE: tuple[str, int | None, dict[str, str]] | None = None

_PAID_ENGINE_SPECS = {
    'bocha': {
        'env': 'BOCHA_API_KEY',
        'url': 'https://api.bochaai.com/v1/web-search',
        'method': 'POST',
        'auth': ('Authorization', 'Bearer '),
        'rows_path': ('data.webPages.value', 'webPages.value', 'results'),
        'fields': ('name|title', 'url|link', 'snippet|summary|description', 'datePublished|dateLastCrawled|published'),
    },
    'parallel': {
        'env': 'PARALLEL_API_KEY',
        'url': 'https://api.parallel.ai/v1beta/search',
        'method': 'POST',
        'auth': ('x-api-key', ''),
        'extra_headers': {'parallel-beta': 'search-extract-2025-10-10'},
        'rows_path': ('results',),
        'fields': ('title', 'url', 'excerpts|snippet|content', 'publish_date|published'),
    },
    'perplexity': {
        'env': 'PERPLEXITY_API_KEY',
        'url': 'https://api.perplexity.ai/search',
        'method': 'POST',
        'auth': ('Authorization', 'Bearer '),
        'rows_path': ('results',),
        'fields': ('title', 'url', 'snippet|content', 'date|published'),
    },
    'tavily': {
        'env': 'TAVILY_API_KEY',
        'url': 'https://api.tavily.com/search',
        'method': 'POST',
        'auth': None,
        'rows_path': ('results',),
        'fields': ('title', 'url', 'content|snippet', 'published_date|published'),
    },
    'serper': {
        'env': 'SERPER_API_KEY',
        'url': 'https://google.serper.dev/search',
        'method': 'POST',
        'auth': ('X-API-KEY', ''),
        'rows_path': ('organic', 'results'),
        'fields': ('title', 'link|url', 'snippet', 'date|published'),
    },
    'brave': {
        'env': 'BRAVE_API_KEY',
        'url': 'https://api.search.brave.com/res/v1/web/search',
        'method': 'GET',
        'auth': ('X-Subscription-Token', ''),
        'rows_path': ('web.results', 'results'),
        'fields': ('title', 'url', 'description|snippet', 'page_age|published'),
    },
    'brave-context': {
        'env': 'BRAVE_API_KEY',
        'url': 'https://api.search.brave.com/res/v1/llm/context',
        'method': 'GET',
        'auth': ('X-Subscription-Token', ''),
        'rows_path': ('grounding.generic', 'web.results', 'results'),
        'fields': ('title', 'url', 'snippets|description|snippet', 'page_age|published'),
    },
    'valyu': {
        'env': 'VALYU_API_KEY',
        'url': 'https://api.valyu.ai/v1/search',
        'method': 'POST',
        'auth': ('x-api-key', ''),
        'rows_path': ('results', 'data'),
        'fields': ('title', 'url', 'content|snippet|description', 'publication_date|published'),
    },
    'jina': {
        'env': 'JINA_API_KEY',
        'url': 'https://s.jina.ai/',
        'method': 'GET',
        'auth': ('Authorization', 'Bearer '),
        'extra_headers': {'X-Respond-With': 'no-content'},
        'rows_path': ('data', 'results'),
        'fields': ('title', 'url', 'description|content|snippet', 'publishedTime|published'),
    },
}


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


def _dot_get(obj: dict, dotted: str):
    cur = obj
    for part in dotted.split('.'):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _first_field(row: dict, alternatives: str):
    for key in alternatives.split('|'):
        val = row.get(key)
        if val is None or val == '':
            continue
        if isinstance(val, list):
            joined = ' '.join(str(x).strip() for x in val if x is not None and str(x).strip())
            if joined:
                return joined
            continue
        return str(val).strip()
    return ''


def _paid_payload_and_url(engine: str, key: str, q_eff: str, *, site: str | None, count: int) -> tuple[str, bytes | None]:
    spec = _PAID_ENGINE_SPECS[engine]
    base_url = spec['url']
    if spec['method'] == 'GET':
        params = {'q': q_eff}
        if engine in {'brave', 'brave-context'}:
            params['count'] = str(min(count, 20))
        if engine == 'brave-context':
            params['maximum_number_of_tokens'] = '8192'
            params['maximum_number_of_urls'] = str(min(count, 10))
        return public_url(base_url + '?' + urlencode(params)), None
    capped = min(count, 20)
    if engine == 'bocha':
        body = {'query': q_eff, 'count': capped, 'summary': True}
    elif engine == 'parallel':
        body = {'objective': q_eff, 'search_queries': [q_eff], 'max_results': capped, 'mode': 'fast'}
        if site:
            body['source_policy'] = {'include_domains': [site]}
    elif engine == 'perplexity':
        body = {'query': q_eff, 'max_results': capped}
        if site:
            body['search_domain_filter'] = [site]
    elif engine == 'tavily':
        body = {'api_key': key, 'query': q_eff, 'max_results': capped, 'search_depth': 'basic'}
        if site:
            body['include_domains'] = [site]
    elif engine == 'serper':
        body = {'q': q_eff, 'num': capped}
    elif engine == 'valyu':
        body = {'query': q_eff, 'max_num_results': capped}
        if site:
            body['included_sources'] = [site]
    else:
        body = {'query': q_eff, 'limit': capped}
    return public_url(base_url), json.dumps(body, ensure_ascii=False).encode('utf-8')


def _extract_paid_rows(engine: str, obj: dict) -> list[dict]:
    spec = _PAID_ENGINE_SPECS[engine]
    items = None
    for path in spec['rows_path']:
        found = _dot_get(obj, path)
        if isinstance(found, list):
            items = found
            break
    if not isinstance(items, list):
        raise Failure('content_error', f'{engine} response schema mismatch')
    f_title, f_url, f_snip, f_pub = spec['fields']
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = _first_field(item, f_url)
        title = _first_field(item, f_title)
        if not url or not title:
            continue
        pub = _first_field(item, f_pub) or None
        rows.append({
            'title': title,
            'url': url,
            'snippet': _first_field(item, f_snip)[:2000],
            'published': pub,
        })
    return rows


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


def _race_tier1_engines(racers, *, site, fallback_states):
    """Race free Tier-1 engines concurrently with up to 0.8s priority grace for open-websearch."""
    engine_failures: dict[str, dict] = {}
    any_clean_empty = False
    winner = None  # (rank_idx, name, raw, extra, already_paged)
    grace_deadline = None

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(racers), thread_name_prefix='wsc-race')
    try:
        future_meta = {}
        for idx, (name, fn, already_paged) in enumerate(racers):
            ctx = contextvars.copy_context()
            fut = pool.submit(ctx.run, fn)
            future_meta[fut] = (idx, name, already_paged)

        pending = set(future_meta.keys())
        while pending:
            if winner is not None and winner[1] == 'open-websearch':
                break
            ow_pending = any(future_meta[f][1] == 'open-websearch' for f in pending)
            if winner is not None and not ow_pending:
                break
            if grace_deadline is not None:
                rem = remaining_safe()
                wait_timeout = min(grace_deadline - time.monotonic(), rem) if rem > 0 else 0
                if wait_timeout <= 0:
                    break
            else:
                rem = remaining_safe()
                if rem <= 0:
                    for pf in list(pending):
                        _, pname, _ = future_meta[pf]
                        engine_failures.setdefault(pname, {'state': 'timeout', 'reason': 'Race deadline exceeded'})
                    break
                wait_timeout = max(0.05, rem)

            done, pending = concurrent.futures.wait(
                pending,
                timeout=wait_timeout,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                for pf in list(pending):
                    _, pname, _ = future_meta[pf]
                    engine_failures.setdefault(pname, {'state': 'timeout', 'reason': 'Race deadline exceeded'})
                break

            done_sorted = sorted(done, key=lambda f: future_meta[f][0])
            for fut in done_sorted:
                idx, name, already_paged = future_meta[fut]
                try:
                    raw, extra = fut.result()
                except Failure as exc:
                    if exc.state not in fallback_states:
                        raise
                    engine_failures[name] = {'state': exc.state, 'reason': exc.reason}
                    continue
                if _has_matching_rows(raw, site):
                    if winner is None or idx < winner[0]:
                        winner = (idx, name, raw, extra, already_paged)
                else:
                    any_clean_empty = True
                    engine_failures[name] = {'state': 'empty', 'reason': '0 matching rows'}

            if winner is not None:
                if winner[1] == 'open-websearch':
                    break
                ow_still_pending = any(future_meta[f][1] == 'open-websearch' for f in pending)
                if not ow_still_pending:
                    break
                if grace_deadline is None:
                    rem = remaining_safe()
                    if rem <= 0:
                        break
                    grace_deadline = time.monotonic() + min(0.8, rem)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return winner, engine_failures, any_clean_empty


def _attach_fallback_failures(meta, engine_failures):
    if engine_failures:
        merged = dict(engine_failures)
        merged.update(meta.get('engine_failures') or {})
        meta['engine_failures'] = merged
        if 'exa' in engine_failures:
            meta['primary_engine_failure'] = {'engine': 'exa', **engine_failures['exa']}
    return meta


def _search_web_with_fallback(query, *, site=None, after=None, before=None, language=None, limit=5, page=1, official=False, platform=None, headless_only=False):
    """Route Tier-0 APIs -> Exa -> [X fast local CLI] -> parallel race -> searxng -> local CLI/OpenCLI."""
    from . import local_cli_fallback, search_registry

    fallback_states = {'cooldown', 'rate_limited', 'unavailable', 'network_error', 'blocked', 'timeout', 'content_error'}
    q_eff = f'{query} site:{site}' if site else query
    engine_failures: dict[str, dict] = {}
    any_clean_empty = False
    local_cli_enabled = local_cli_fallback.is_enabled()

    # Stage 0: Pluggable Tier-0 API-key engines (zero overhead when no API keys exist).
    paid_raw, paid_meta, paid_failures, paid_empty = _paid_tier_search(query, site=site, limit=min(limit * page, 50))
    engine_failures.update(paid_failures)
    any_clean_empty = any_clean_empty or paid_empty
    if paid_raw is not None:
        return paid_raw, paid_meta

    # Stage 1: Primary keyless MCP engine (Exa).
    t_exa = time.monotonic()
    try:
        raw, extra = web_search(query, site=site, after=after, before=before, language=language, limit=limit, page=page, official=official)
        if _has_matching_rows(raw, site):
            meta = dict(extra)
            meta['engine'] = 'exa'
            meta['already_paged'] = False
            if engine_failures:
                meta['engine_failures'] = dict(engine_failures)
            return raw, meta
        any_clean_empty = True
        engine_failures['exa'] = {'state': 'empty', 'reason': '0 matching rows'}
        with contextlib.suppress(Exception):
            from . import router as _router_mod

            _router_mod.BanditRouter().record_outcome(
                platform=platform or 'web',
                engine='exa',
                usable=False,
                total_ms=(time.monotonic() - t_exa) * 1000.0,
            )
    except Failure as exc:
        if exc.state not in fallback_states:
            raise
        engine_failures['exa'] = {'state': exc.state, 'reason': exc.reason}
        with contextlib.suppress(Exception):
            from . import router as _router_mod

            _router_mod.BanditRouter().record_outcome(
                platform=platform or 'web',
                engine='exa',
                usable=False,
                total_ms=(time.monotonic() - t_exa) * 1000.0,
                blocked=(exc.state in {'rate_limited', 'blocked', 'cooldown'}),
            )

    # Stage 1b: Headless X/Twitter fast-path (avoids slow unindexed web race on x.com / twitter.com).
    tried_headless_cli: set[str] = set()
    is_x_target = (platform in {'x', 'twitter'}) or (site and str(site).lower().lstrip('.') in {'x.com', 'twitter.com'})
    if local_cli_enabled and is_x_target:
        cli_raw, cli_meta, cli_failures = local_cli_fallback.search_local_cli(
            platform or 'x', query, site=site, after=after, before=before,
            language=language, limit=limit, page=page, headless_only=True,
        )
        engine_failures.update(cli_failures)
        tried_headless_cli.update(cli_failures.keys())
        if cli_raw is not None:
            return cli_raw, _attach_fallback_failures(dict(cli_meta), engine_failures)

    # Stage 2: Parallel race across fast free Tier-1 engines (0.8s priority grace for open-websearch).
    racers = (
        ('open-websearch', lambda: _open_websearch(query, site=site, limit=min(limit * page, 50)), False),
        ('ddgs', lambda: search_registry.fetch_protocol('engines', q_eff, after=after, before=before, language=language, limit=limit, page=page), True),
        ('bing-cn', lambda: search_registry.fetch_protocol('bing-cn', q_eff, after=after, before=before, language=language, limit=limit, page=page), True),
    )
    winner, race_failures, race_empty = _race_tier1_engines(racers, site=site, fallback_states=fallback_states)
    engine_failures.update(race_failures)
    any_clean_empty = any_clean_empty or race_empty
    if winner is not None:
        _, name, raw, extra, already_paged = winner
        meta = dict(extra)
        meta['engine'] = f'{name} (fallback)'
        meta['already_paged'] = already_paged
        return raw, _attach_fallback_failures(meta, engine_failures)

    # Stage 3: Final SearXNG fallback when all Tier-1 engines failed or returned empty.
    try:
        raw, extra = search_registry.fetch_protocol('searxng', q_eff, after=after, before=before, language=language, limit=limit, page=page)
        if _has_matching_rows(raw, site):
            meta = dict(extra)
            meta['engine'] = 'searxng (fallback)'
            meta['already_paged'] = True
            return raw, _attach_fallback_failures(meta, engine_failures)
        any_clean_empty = True
        engine_failures['searxng'] = {'state': 'empty', 'reason': '0 matching rows'}
    except Failure as exc:
        if exc.state not in fallback_states:
            raise
        engine_failures['searxng'] = {'state': exc.state, 'reason': exc.reason}

    # Stage 4: Local native CLIs & manifest-verified read-only OpenCLI adapters (LinkedIn excluded).
    if local_cli_enabled:
        cli_raw, cli_meta, cli_failures = local_cli_fallback.search_local_cli(
            platform or 'web', query, site=site, after=after, before=before,
            language=language, limit=limit, page=page, headless_only=headless_only,
            skip_labels=frozenset(tried_headless_cli),
        )
        engine_failures.update(cli_failures)
        if cli_raw is not None:
            return cli_raw, _attach_fallback_failures(dict(cli_meta), engine_failures)

    if any_clean_empty:
        return [], {
            'provider': 'exa',
            'engine': 'fallback_chain_empty',
            'engine_failures': engine_failures,
            'already_paged': True,
        }
    raise Failure(
        'unavailable',
        'All web search engines failed: ' + ', '.join(f'{k}={v["state"]}' for k, v in engine_failures.items()),
        engines={k: v['state'] for k, v in engine_failures.items()},
    )


def _plain(value):
    if isinstance(value, list):
        value = value[0] if value else ''
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', str(value or '')))).strip()


def _date(value):
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value, dt.timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    text = str(value or '')
    match = re.match(r'\d{4}-\d{2}-\d{2}', text)
    if match:
        try:
            return dt.date.fromisoformat(match.group()).isoformat()
        except ValueError:
            return None
    return None


def _crossref_date(record):
    """Keep date-parts precision; bounds express uncertainty, not a publication day."""
    for field in ('published', 'published-print', 'published-online', 'issued'):
        value = record.get(field)
        vectors = value.get('date-parts') if isinstance(value, dict) else None
        if not isinstance(vectors, list) or len(vectors) != 1:
            continue
        parts = vectors[0]
        if not isinstance(parts, list) or not 1 <= len(parts) <= 3 or any(type(x) is not int for x in parts):
            continue
        year = parts[0]
        month = parts[1] if len(parts) > 1 else 1
        day = parts[2] if len(parts) > 2 else 1
        try:
            start = dt.date(year, month, day)
            end = (dt.date(year, 12, 31) if len(parts) == 1 else
                   dt.date(year, month, calendar.monthrange(year, month)[1]) if len(parts) == 2 else start)
        except (ValueError, OverflowError):
            continue
        published = '-'.join(f'{x:04d}' if index == 0 else f'{x:02d}' for index, x in enumerate(parts))
        return {'published': published, 'published_precision': ('year', 'month', 'day')[len(parts) - 1],
                'published_date_parts': list(parts), 'published_source': field,
                'published_range': {'start': start.isoformat(), 'end': end.isoformat()}}
    return {'published': None, 'published_precision': 'unknown', 'published_date_parts': None,
            'published_source': None, 'published_range': None}


def canonical_result_url(url):
    source = public_url(url)
    p = urlsplit(source)
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in {'fbclid', 'gclid', 'ref', 'spm_id_from'}]
    host = p.hostname.removeprefix('www.')
    return urlunsplit(('https', host, p.path.rstrip('/') or '/', urlencode(sorted(query)), ''))


def normalize_results(raw, platform, *, site=None, after=None, before=None, language=None, official=False, limit=5, diagnostics=None, extra_domains=()):
    rows, seen = [], set()
    diag = {'raw_candidates': len(raw), 'excluded': {}, 'deduplicated': 0}
    allowed_domains = tuple({str(d).lower().lstrip('.') for d in (site, *extra_domains) if d})
    def excluded(reason):
        diag['excluded'][reason] = diag['excluded'].get(reason, 0) + 1
    for record in raw:
        if not isinstance(record, dict):
            raise Failure('content_error', 'Search record is not an object')
        title = _plain(record.get('title') or record.get('full_name'))
        url = record.get('url') or record.get('html_url') or record.get('arcurl')
        if platform == 'bilibili':
            if not record.get('bvid') or not title:
                raise Failure('content_error', 'Bilibili video record lacks title/bvid')
            url = 'https://www.bilibili.com/video/' + quote(str(record['bvid']), safe='')
        if not title or not url:
            raise Failure('content_error', 'Search record lacks a title or public URL')
        try:
            url = public_url(str(url))
            key = canonical_result_url(url)
        except Failure:
            excluded('unsafe_url')
            continue  # Never surface private/credential-bearing search links.
        host = urlsplit(url).hostname
        if allowed_domains and not any(host == dom or host.endswith('.' + dom) for dom in allowed_domains):
            excluded('domain')
            continue
        date_info = _crossref_date(record) if platform == 'papers' else None
        published = date_info['published'] if date_info else _date(record.get('published') or record.get('publishedDate') or record.get('pubdate') or record.get('created_at'))
        bounds = date_info['published_range'] if date_info else {'start': published, 'end': published} if published else None
        lang = record.get('language') or (record.get('lang') if platform != 'github' else None)
        if after and (not bounds or bounds['start'] < after):
            excluded('missing_date' if not bounds else 'date_bounds')
            continue
        if before and (not bounds or bounds['end'] > before):
            excluded('missing_date' if not bounds else 'date_bounds')
            continue
        if language and (not lang or str(lang).casefold() != language.casefold()):
            excluded('missing_language' if not lang else 'language')
            continue
        if official and not site:
            raise Failure('rejected', '--official requires an explicit --site to identify the requested primary source')
        doi = str(record.get('DOI') or '').casefold()
        identity = 'doi:' + doi if doi else key
        if identity in seen:
            diag['deduplicated'] += 1
            continue
        seen.add(identity)
        row = {'title': title, 'url': url, 'snippet': _plain(record.get('snippet') or record.get('description') or record.get('text') or record.get('abstract'))[:2000],
               'platform': platform, 'published': published, 'language': lang,
               'official': 'site-constrained-unverified' if official else 'unverified'}
        if date_info:
            row.update(date_info)
        # Preserve legacy API fields while providing one normalized record shape.
        for name in ('full_name', 'html_url', 'description', 'updated_at', 'bvid', 'aid', 'author', 'duration', 'DOI', 'publisher'):
            if name in record:
                row[name] = record[name]
        rows.append(row)
    diag.update(eligible=len(rows), returned=min(len(rows), limit))
    if diagnostics is not None:
        diagnostics.update(diag)
    return rows[:limit]


def _search(platform, query, *, site=None, after=None, before=None, language=None, limit=5, page=1, official=False, cache_ttl=0, _headless_local_cli=False):
    from . import local_cli_fallback, search_registry
    spec = search_registry.PLATFORMS.get(platform)
    started = time.monotonic()
    provider = spec.provider if spec and spec.tier == 'protocol' else 'exa' if spec else platform
    with operation():
        try:
            if isinstance(cache_ttl, bool) or not isinstance(cache_ttl, int) or not 0 <= cache_ttl <= MAX_TTL:
                raise Failure('rejected', 'Invalid cache TTL')
            if spec is None or spec.tier == 'browser' or not str(query).strip() or len(query) > 2000 or not 1 <= limit <= 50 or not 1 <= page <= 100:
                raise Failure('rejected', 'Invalid search platform, query, limit (1..50), or page (1..100)',
                              available=sorted(search_registry.PROTOCOL_PLATFORMS + search_registry.SITE_PLATFORMS),
                              browser_only=sorted(search_registry.BROWSER_PLATFORMS))
            for value in (after, before):
                if value and _date(value) != value:
                    raise Failure('rejected', 'Dates must use YYYY-MM-DD')
            if after and before and after > before:
                raise Failure('rejected', '--after must not follow --before')
            if language and not re.fullmatch(r'[A-Za-z0-9_+#.-]{1,40}', language):
                raise Failure('rejected', 'Language must be a language tag or GitHub programming language')
            # tier=site platforms carry their own domain; an explicit --site must
            # agree with it, otherwise the caller would silently get a different
            # platform's pages back under the requested platform's name.
            if spec.tier == 'site':
                if site:
                    if '/' in site or ':' in site:
                        site = urlsplit(public_url(site)).hostname
                    else:
                        site = urlsplit(public_url('https://' + site)).hostname
                    if not (site == spec.domain or site.endswith('.' + spec.domain) or spec.domain.endswith('.' + site)):
                        raise Failure('rejected', f'--site {site!r} contradicts platform {platform!r} ({spec.domain})')
                site = spec.domain
                official = official or True  # the site constraint is the primary source
            elif site:
                if '/' in site or ':' in site:
                    site = urlsplit(public_url(site)).hostname
                else:
                    site = urlsplit(public_url('https://' + site)).hostname
            if official and not site:
                raise Failure('rejected', '--official requires --site; the CLI cannot infer an official domain')

            local_cli_enabled = local_cli_fallback.is_enabled()
            search_key = (
                STATE.cache_key(
                    'search-v1',
                    platform,
                    json.dumps(
                        {
                            'q': query,
                            'site': site,
                            'after': after,
                            'before': before,
                            'language': language,
                            'limit': limit,
                            'page': page,
                            'official': official,
                            'local_cli': local_cli_enabled,
                        },
                        sort_keys=True,
                    ),
                )
                if cache_ttl else None
            )
            with cache_flight(search_key):
                if cache_ttl:
                    cached = state_call('get', search_key, cache_ttl, False)
                    if cached is not None and not cached.get('cache_stale'):
                        cached_provider = cached.get('source', {}).get('provider') or provider
                        record_operation('search', cached_provider, cached.get('state', 'read_ok'), started)
                        with contextlib.suppress(Exception):
                            from . import router as _router_mod

                            _router_mod.BanditRouter().record_outcome(
                                platform=platform,
                                engine=str(cached.get('source', {}).get('engine') or cached_provider),
                                usable=bool(cached.get('data')),
                                total_ms=(time.monotonic() - started) * 1000.0,
                                returned=len(cached.get('data') or []),
                                cache_hit=1,
                            )
                        return cached

                can_protocol_local_fallback = (
                    local_cli_enabled
                    and spec.tier == 'protocol'
                    and platform not in search_registry.OPT_IN_PLATFORMS
                    and platform not in {'web', 'github', 'papers'}
                )
                if spec.tier != 'site' and platform != 'web' and not can_protocol_local_fallback:
                    check_cooldown(provider)
                meta = {'provider': provider, 'date_semantics': 'inclusive publication/creation date bounds',
                        'tier': spec.tier}

                def _fetch_protocol_or_bili():
                    if spec.mode not in {'exa', 'github', 'bilibili', 'crossref'}:
                        return search_registry.fetch_protocol(
                            platform, query, after=after, before=before,
                            language=language, limit=limit, page=page,
                        )
                    response = json_read('https://api.bilibili.com/x/web-interface/search/all/v2?' + urlencode({'keyword': query, 'page': page, 'pagesize': limit}))
                    data = response['data']
                    groups = data.get('data', {}).get('result') if isinstance(data, dict) and isinstance(data.get('data'), dict) else None
                    if not isinstance(groups, list):
                        raise Failure('content_error', 'Bilibili result schema mismatch')
                    items = [row for group in groups if isinstance(group, dict) and group.get('result_type') == 'video' for row in group.get('data', [])]
                    return items, {'url': response['url'], 'filter_note': 'Publication dates are filtered locally; missing language metadata is excluded when --language is set.'}

                if spec.tier == 'protocol' and (spec.mode not in {'exa', 'github', 'bilibili', 'crossref'} or platform == 'bilibili'):
                    primary_exc = None
                    raw = []
                    if can_protocol_local_fallback:
                        try:
                            check_cooldown(provider)
                            raw, extra = _fetch_protocol_or_bili()
                            meta.update(extra)
                        except Failure as exc:
                            if exc.state not in {'cooldown', 'rate_limited', 'unavailable', 'network_error', 'blocked', 'timeout', 'content_error'}:
                                raise
                            primary_exc = exc
                        if primary_exc is not None or not raw:
                            cli_raw, cli_meta, cli_failures = local_cli_fallback.search_local_cli(
                                platform, query, site=site, after=after, before=before,
                                language=language, limit=limit, page=page,
                                headless_only=_headless_local_cli,
                            )
                            if cli_raw is not None:
                                raw = cli_raw
                                pf = {'engine': platform, 'state': primary_exc.state if primary_exc else 'empty',
                                      'reason': primary_exc.reason if primary_exc else '0 matching rows'}
                                eff_failures = {platform: {'state': pf['state'], 'reason': pf['reason']}, **cli_failures}
                                meta.update(cli_meta)
                                meta['engine_failures'] = eff_failures
                                meta['primary_engine_failure'] = pf
                            elif primary_exc is not None:
                                raise primary_exc
                    else:
                        raw, extra = _fetch_protocol_or_bili()
                        meta.update(extra)
                elif spec.tier == 'site' or platform == 'web':
                    raw, extra = _search_web_with_fallback(
                        query, site=site, after=after, before=before, language=language,
                        limit=limit, page=page, official=official, platform=platform,
                        headless_only=_headless_local_cli,
                    )
                    meta.update(extra)
                    if spec.tier == 'site':
                        meta['tier_note'] = (
                            f'No public search endpoint for {platform}; results come from a web '
                            f'provider constrained to {spec.domain}. An empty result is reported as '
                            f'zero records, not as success.'
                        )
                elif platform == 'github':
                    text = query
                    if after:
                        text += ' created:>=' + after
                    if before:
                        text += ' created:<=' + before
                    if language:
                        text += ' language:' + language
                    response = json_read('https://api.github.com/search/repositories?' + urlencode({'q': text, 'per_page': limit, 'page': page}))
                    data = response['data']
                    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
                        raise Failure('content_error', 'GitHub result schema mismatch')
                    raw = data['items']
                    meta.update(url=response['url'], total_results=data.get('total_count'), incomplete_results=data.get('incomplete_results'), language_semantics='primary repository programming language')
                else:
                    params = {'query': query, 'rows': limit, 'offset': (page - 1) * limit}
                    filters = [key + ':' + value for key, value in [('from-pub-date', after), ('until-pub-date', before)] if value]
                    if filters:
                        params['filter'] = ','.join(filters)
                    response = json_read('https://api.crossref.org/works?' + urlencode(params))
                    data = response['data']
                    message = data.get('message') if isinstance(data, dict) and data.get('status') == 'ok' else None
                    if not isinstance(message, dict) or not isinstance(message.get('items'), list):
                        raise Failure('content_error', 'Crossref works schema mismatch')
                    raw = []
                    for item in message['items']:
                        if not isinstance(item, dict):
                            raise Failure('content_error', 'Crossref work is not an object')
                        item = dict(item)
                        item['url'] = item.get('URL') or ('https://doi.org/' + quote(item['DOI'], safe='/') if item.get('DOI') else None)
                        raw.append(item)
                    meta.update(url=response['url'], total_results=message.get('total-results'),
                                date_semantics='Inclusive bounds; the entire possible publication interval must satisfy requested dates',
                                filter_note='Crossref year/month/day precision is preserved. Interval bounds are uncertainty, not an exact publication date; missing or overlapping dates do not pass filters. DOI landing links are not full-text retrieval.')
                filter_diagnostics = {}
                already_paged = bool(meta.pop('already_paged', False))
                extra_domains = tuple(meta.pop('extra_allowed_domains', ()) or ())
                auth_identity = meta.pop('identity', None)
                norm_limit = limit if (already_paged or platform != 'web') else limit * page
                rows = normalize_results(raw, platform, site=site, after=after, before=before,
                                         language=language, official=official, limit=norm_limit,
                                         diagnostics=filter_diagnostics, extra_domains=extra_domains)
                if platform == 'web' and not already_paged:
                    rows = rows[(page - 1) * limit:page * limit]
                result = {'state': 'read_ok', 'platform': platform, 'data': rows, 'page': page, 'limit': limit,
                          'returned': len(rows), 'filters': {'site': site, 'after': after, 'before': before, 'language': language, 'official': official},
                          'source': meta, 'filter_diagnostics': {**filter_diagnostics, 'page_returned': len(rows)},
                          'fetched_at': now(), 'cache_hit': False,
                          'expires_at': (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=cache_ttl)).isoformat() if cache_ttl else None,
                          'note': 'Search records are unverified evidence. Local filters can reduce a provider page; missing metadata does not pass a requested filter.'}
                if auth_identity:
                    result['identity'] = auth_identity
                for name in ('url', 'incomplete_results'):
                    if name in meta:
                        result[name] = meta[name]
                if cache_ttl and rows:
                    cache_info = state_call('put', search_key, result, cache_ttl)
                    if cache_info:
                        result.update(cache_info)
                record_operation('search', meta.get('provider') or provider, 'read_ok', started)
                with contextlib.suppress(Exception):
                    from . import router as _router_mod

                    _router_mod.BanditRouter().record_outcome(
                        platform=platform,
                        engine=str(meta.get('engine') or meta.get('provider') or provider),
                        usable=bool(rows),
                        total_ms=(time.monotonic() - started) * 1000.0,
                        returned=len(rows),
                        cache_hit=1 if result.get('cache_hit') else 0,
                    )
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


def failure_result(exc):
    return {'state': exc.state, 'reason': exc.reason, **exc.details}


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


def _token_rerank(order, catalog, query):
    """Second-stage ordering that reuses deedy5/ddgs's token filter ranker.

    RRF only knows *order within a provider*; it cannot tell that a fused row
    shares no words with the query.  Rather than write another tokenizer and
    another wikipedia heuristic, reuse ``ddgs.similarity.SimpleFilterRanker``
    (MIT, already installed as a dependency) and keep the RRF relative order
    inside each of its buckets — a stable sort, so fusion still decides ties.
    """
    try:
        from ddgs.similarity import SimpleFilterRanker
    except ImportError:
        return order
    docs = [{'href': catalog[key]['url'], 'title': catalog[key]['title'],
             'body': catalog[key]['snippet'] or ''} for key in order]
    ranked = SimpleFilterRanker().rank(docs, query)
    url_to_key = {catalog[key]['url']: key for key in order}
    key_set = set(order)
    ordered_keys, seen = [], set()
    for doc in ranked:
        href = doc.get('href') or ''
        key = url_to_key.get(href) or (href if href in key_set else canonical_result_url(href))
        if key in key_set and key not in seen:
            ordered_keys.append(key)
            seen.add(key)
    # Anything the ranker dropped keeps its RRF position rather than vanishing:
    # a reranker must reorder, never silently delete evidence.
    for key in order:
        if key not in seen:
            ordered_keys.append(key)
            seen.add(key)
    return ordered_keys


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
    from . import search_registry
    if platforms:
        chosen = list(platforms)
    elif not os.environ.get('PYTEST_CURRENT_TEST') and os.environ.get('WSC_FEDERATED_FULL') != '1':
        try:
            import sys as _sys
            repo_root = str(HERE.parents[3])
            if repo_root not in _sys.path and (HERE.parents[3] / 'wsc').is_dir():
                _sys.path.insert(0, repo_root)
            from wsc.registry import get_registry

            hs_mod = get_registry().get_capsule_module('hedged_search')
            chosen = hs_mod.select_intent_platforms(query, search_registry.federated_default()) if hs_mod else list(search_registry.federated_default())
        except Exception:
            chosen = list(search_registry.federated_default())
    else:
        chosen = list(search_registry.federated_default())
    unknown = [p for p in chosen if p not in search_registry.PLATFORMS]
    if unknown:
        raise Failure('rejected', f'Unknown platforms in --platforms: {unknown}',
                      available=sorted(search_registry.PLATFORMS))
    if not str(query).strip():
        raise Failure('rejected', 'Query must not be empty')
    started = time.monotonic()
    results, failures = {}, {}
    guard = threading.Lock()
    partial = [False]
    per_query = max(1, min(int(limit), 50))
    with operation(budget):
        def run_all():
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(chosen)))) as pool:
                futures = {pool.submit(_search, name, query, after=after, before=before, language=language,
                                       limit=per_query, page=1, official=official,
                                       cache_ttl=(0 if os.environ.get('PYTEST_CURRENT_TEST') else 120),
                                       _headless_local_cli=True): name for name in chosen}
                for future in concurrent.futures.as_completed(futures):
                    name = futures[future]
                    try:
                        payload = future.result()
                    except Failure as exc:
                        with guard:
                            failures[name] = {'state': exc.state, 'reason': scrub_url_credentials(exc.reason)}
                        continue
                    except Exception as exc:  # a broken adapter must not sink the federation
                        with guard:
                            failures[name] = {'state': 'execution_error', 'reason': scrub_url_credentials(str(exc))[:200]}
                        continue
                    with guard:
                        results[name] = payload
        # A federated query must not outlive its budget: collect whatever landed.
        # The collector thread is a daemon, so a timed-out collection leaves
        # workers running.  They can still append to `results`, so (a) every
        # mutation takes the lock and (b) the payload is marked partial — claiming
        # `read_ok` for a truncated sweep is the failure mode this guards.
        thread = threading.Thread(target=run_all, daemon=True)
        thread.start()
        thread.join(timeout=max(1.0, remaining()))
        with guard:
            if thread.is_alive():
                partial[0] = True
                failures['__budget__'] = {'state': 'timeout',
                                          'reason': 'Federated collection exceeded the shared budget; '
                                                    'results below are partial'}
            snapshot = dict(results)
            returned_snap = sorted(results)
            failures_snap = dict(failures)
    scores, order, catalog = {}, [], {}
    for name, payload in snapshot.items():
        for rank, row in enumerate(payload.get('data') or [], start=1):
            key = canonical_result_url(row['url'])
            catalog.setdefault(key, {'url': row['url'], 'title': row['title'], 'snippet': row.get('snippet') or '',
                                     'published': row.get('published'), 'platforms': [], 'ranks': {}})
            entry = catalog[key]
            if not entry['snippet'] and row.get('snippet'):
                entry['snippet'] = row['snippet']
            if name not in entry['platforms']:
                entry['platforms'].append(name)
                entry['ranks'][name] = rank
                scores[key] = scores.get(key, 0.0) + 1.0 / (60 + rank)
                if key not in order:
                    order.append(key)
    order.sort(key=lambda k: (-scores[k], k))
    fusion_desc = 'reciprocal_rank_fusion(k=60); rank-only, not a credibility score'
    rerank_desc = 'none'
    data_out: list[dict]

    if rerank:
        from . import dedup as _dedup_mod, rerank as _rerank_mod

        lists_by_plat = {name: (payload.get('data') or []) for name, payload in snapshot.items()}
        fused_rows = _dedup_mod.deduplicate_results(
            _rerank_mod.convex_fuse(lists_by_plat, query=query),
        )
        reranked_rows, rr_meta = _rerank_mod.rerank_items(query, fused_rows, backend='auto')
        data_out = []
        for row in reranked_rows:
            k = canonical_result_url(row['url']) if row.get('url') else ''
            cat = catalog.get(k, {})
            plats = row.get('sources') or cat.get('platforms') or ([row.get('platform')] if row.get('platform') else [])
            merged_row = {
                **row,
                'platforms': plats,
                'ranks': row.get('ranks_by_source') or cat.get('ranks', {}),
                'score': round(float(row.get('rerank_score') if row.get('rerank_score') is not None else row.get('fusion_score', 0.0)), 6),
                'platform_count': len(plats),
            }
            data_out.append(merged_row)
        fusion_desc = 'convex_combination + minhash_simhash_dedup'
        rerank_desc = str(rr_meta.get('reranker') or 'bm25_authority')
    else:
        data_out = [dict(catalog[key], score=round(scores[key], 6), platform_count=len(catalog[key]['platforms']))
                    for key in order]
        if dedup and data_out:
            from . import dedup as _dedup_mod

            data_out = _dedup_mod.deduplicate_results(data_out)
            fusion_desc = 'reciprocal_rank_fusion(k=60) + minhash_simhash_dedup'

    return {
        # `read_ok` with an empty catalogue would claim a successful sweep that
        # returned nothing; `partial` distinguishes "budget ran out" from "all
        # platforms answered and the answer was empty".
        'state': 'read_ok' if (data_out and not partial[0]) else ('partial' if data_out else 'content_error'),
        'partial': partial[0],
        'query': query,
        'platforms_requested': chosen,
        'platforms_returned': returned_snap,
        'platforms_failed': failures_snap,
        'data': data_out,
        'returned': len(data_out),
        'fusion': fusion_desc,
        'rerank': rerank_desc,
        'elapsed_seconds': round(time.monotonic() - started, 2),
        'note': 'Fused rows are unverified evidence. Cross-platform agreement raises rank, not truth.',
    }


def run_research(plan):
    from . import research
    started = time.monotonic()
    try:
        validated = research.validate_plan(plan)
        with operation(validated['budget']['seconds']):
            def search_callback(platform, query, *, remaining_seconds=None, timeout=None, **kwargs):
                with operation(min(x for x in (remaining_seconds, timeout, remaining()) if x is not None)):
                    return search(platform, query, **kwargs)
            def read_callback(url, *, remaining_seconds=None, timeout=None, **kwargs):
                with operation(min(x for x in (remaining_seconds, timeout, remaining()) if x is not None)):
                    return read(url, **kwargs)
            result = research.run(plan, search=search_callback, read=read_callback, public_url=public_url)
        record_operation('research', 'other', 'read_ok' if result.get('documents') else 'content_error', started)
        return result
    except research.ResearchError as exc:
        record_operation('research', 'other', exc.state, started)
        raise Failure(exc.state, exc.reason, **exc.details) from None


def read_podcast(url, *, previous=None, shownotes=False, limit=20):
    """Feed and at most five optional episode pages share one operation budget."""
    from . import podcast
    started = time.monotonic()
    if type(limit) is not int or not 1 <= limit <= 30 or type(shownotes) is not bool:
        raise Failure('rejected', 'Podcast limit must be 1..30')
    if previous is not None:
        if not isinstance(previous, (list, dict)) or len(previous) > 5000:
            raise Failure('rejected', 'Previous episode IDs must be a bounded list or ID/hash mapping')
        values = list(previous) + (list(previous.values()) if isinstance(previous, dict) else [])
        if any(not isinstance(value, str) or not 1 <= len(value) <= 128 for value in values):
            raise Failure('rejected', 'Previous IDs and hashes must be strings of 1..128 characters')
    try:
        with operation(60 if shownotes else OP_SECONDS):
            source = public_url(url)
            raw, final, ctype = fetch(source)
            feed = feedparser.parse(raw)
            if not feed.entries:
                raise Failure('content_error', 'No RSS/Atom episodes')
            episodes = podcast.normalize_feed_entries(feed.entries[:30], previous_ids=previous)[:limit]
            attempts = []
            for episode in episodes:
                if not shownotes or episode.get('shownotes') or not episode.get('link'):
                    continue
                if len(attempts) >= 5:
                    episode['shownotes_status'] = 'budget_exhausted'
                    continue
                try:
                    page = read(episode['link'], max_chars=24000)
                    if not page.get('text'):
                        raise Failure('content_error', 'Episode page has no extracted body')
                    episode.update(shownotes=page['text'], shownotes_status='fetched_unverified',
                                   shownotes_source=page.get('resolved_url', page['url']),
                                   shownotes_hash=page['content_hash'], shownotes_partial=page.get('truncated', False))
                    attempts.append({'episode_id': episode['id'], 'state': page['state']})
                except Failure as exc:
                    episode['shownotes_status'] = exc.state
                    attempts.append({'episode_id': episode['id'], **failure_result(exc)})
            result = {'state': 'read_ok', 'url': source, 'resolved_url': final,
                      'source': {'via': 'direct', 'content_type': ctype}, 'fetched_at': now(),
                      'feed': {'title': feed.feed.get('title'), 'link': feed.feed.get('link')},
                      'episodes': episodes, 'returned': len(episodes), 'feed_entries': len(feed.entries),
                      'truncated': len(feed.entries) > len(episodes), 'shownotes_attempts': attempts,
                      'new_count': sum(e.get('is_new') is True for e in episodes) if previous is not None else None,
                      'updated_count': sum(e.get('is_updated') is True for e in episodes) if previous is not None else None,
                      'note': 'RSS summaries, shownotes and transcript references are distinct unverified evidence; audio and transcripts were not downloaded.'}
        record_operation('podcast', 'rss', 'read_ok', started)
        return result
    except Failure as exc:
        record_operation('podcast', 'rss', exc.state, started)
        raise


def input_json(path):
    target = Path(path)
    if not target.is_file() or target.is_symlink() or target.stat().st_size > 65536:
        raise Failure('rejected', 'Expected regular JSON input at most 64 KiB')
    try:
        return json.loads(target.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError):
        raise Failure('rejected', 'Invalid JSON input') from None


def batch(urls, *, workers=4, via='direct', kind='auto', max_chars=24000, offset=0, cache_ttl=0, format='text', section=None, per_host=2, browser_options=None):
    started = time.monotonic()
    if not 1 <= workers <= MAX_WORKERS or not 1 <= len(urls) <= MAX_BATCH or type(per_host) is not int or not 1 <= per_host <= 2:
        record_operation('batch', 'other', 'rejected', started)
        raise Failure('rejected', 'Batch permits 1..32 URLs and 1..4 workers')
    deadline = time.monotonic() + 60
    limiter = HostLimiter(per_host)
    def one(url):
        host_token = _HOST_LIMITER.set(limiter)
        token = _DEADLINE.set(min(deadline, time.monotonic() + OP_SECONDS))
        try:
            return read(url, via, kind, max_chars=max_chars, offset=offset, cache_ttl=cache_ttl, format=format, section=section, browser_options=browser_options)
        except Failure as exc:
            return failure_result(exc)
        except Exception as exc:
            return {'state': 'error', 'reason': type(exc).__name__}
        finally:
            _DEADLINE.reset(token)
            _HOST_LIMITER.reset(host_token)
    # Fairly interleave hosts while preserving the returned input order.
    groups = {}
    for index, url in enumerate(urls):
        try:
            host = urlsplit(str(url)).hostname or ''
        except ValueError:
            host = ''
        groups.setdefault(host, deque()).append(index)
    scheduled = []
    while groups:
        for host in list(groups):
            scheduled.append(groups[host].popleft())
            if not groups[host]:
                del groups[host]
    # Queued items inherit the batch deadline rather than starting fresh budgets.
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        ordered = list(pool.map(one, [urls[i] for i in scheduled]))
        results = [None] * len(urls)
        for index, result in zip(scheduled, ordered):
            results[index] = result
    failed = sum(x.get('state') not in {'read_ok', 'fetched_unverified'} for x in results)
    record_operation('batch', 'other', 'batch_complete', started)
    return {'state': 'batch_complete', 'data': results, 'workers': workers, 'per_host': per_host, 'failed': failed, 'count': len(results)}


def probe(entry):
    start = now()
    test = entry.get('probe')
    result = {'id': entry['id'], 'identity': 'anonymous', 'checked_at': start,
              'scope': entry['scope'], 'state': 'not_tested', 'error': None, 'expires_at': None}
    if not test:
        result['reason'] = entry.get('next', 'No selected public sample')
        return result
    try:
        op = test['op']
        if op == 'search':
            response = search(test.get('platform', entry['id']), test['query'])
        elif op == 'video':
            response = video(test['url'], subtitles=test.get('subtitles', False))
        else:
            response = read(test['url'], test.get('via', 'direct'), test.get('kind', 'auto'))
        content = json.dumps({k: response[k] for k in ('title', 'text', 'data') if k in response}, ensure_ascii=False)
        if test.get('expect') and test['expect'].casefold() not in content.casefold():
            raise Failure('content_error', 'Expected sample content marker absent')
        if 'data' in response and not response['data']:
            raise Failure('content_error', 'Probe yielded no actual records')
        if response.get('state') not in {'read_ok', 'fetched_unverified', 'captions'}:
            raise Failure('content_error', 'Probe response is not retrieved content')
        result.update(state='probe_passed', sample=test, evidence_sha256=hashlib.sha256(content.encode()).hexdigest(),
                      content_chars=len(content), title=response.get('title'),
                      expires_at=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)).isoformat())
    except Failure as exc:
        result.update(state=exc.state, reason=exc.reason, error={'state': exc.state, 'reason': exc.reason})
    except Exception as exc:
        result.update(state='error', reason=type(exc).__name__, error={'state': 'error', 'reason': type(exc).__name__})
    return result


def doctor(live=False, only=None):
    selected = entries()
    if only:
        ids = set(only.split(','))
        if ids - {e['id'] for e in selected}:
            raise Failure('rejected', 'Unknown channel ID')
        selected = [e for e in selected if e['id'] in ids]
    if live and not only:
        raise Failure('rejected', 'Live doctor requires --only with selected sample channels')
    tools = {x: shutil.which(x) for x in ('curl', 'yt-dlp', 'mcporter', 'cap-browser-mcp', 'cap-media')}
    checked = now()
    rows = []
    for entry in selected:
        requirements = entry.get('tools', ['curl'])
        installed = all(tools.get(x) for x in requirements)
        sample = probe(entry) if live else {'state': 'not_tested', 'checked_at': None, 'expires_at': None, 'error': None, 'scope': entry['scope']}
        rows.append({'id': entry['id'], 'state': sample['state'], 'scope': entry['scope'], 'next': entry['next'],
                     'capability': {'operations': entry.get('operations', ['read']), 'scope': entry['scope']},
                     'installed': {'state': 'installed' if installed else 'missing', 'checked_at': checked,
                                   'expires_at': None, 'scope': 'Executable presence only',
                                   'error': None if installed else 'Required executable missing',
                                   'tools': {x: tools.get(x) for x in requirements}},
                     'probe': sample})
    return {'live': live, 'checked_at': checked, 'channels': rows, 'local_tools': tools,
            'note': 'Local checks inspect executable paths only. Live results cover only the selected public sample, time and scope; no account/config/cookie inspection.'}


def main(argv=None):
    from .cli import main as cli_main
    return cli_main(argv)


if __name__ == '__main__':
    raise SystemExit(main())
