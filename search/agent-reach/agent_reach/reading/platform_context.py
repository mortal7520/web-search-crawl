"""Shared operation budgets, public URL normalization, and response errors."""

import contextlib
import contextvars
import datetime as dt
import re
import threading
import time
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from agent_reach.utils.url import normalize_public_http_url


OP_SECONDS = 30
MAX_WORKERS = 4
MAX_BATCH = 32
_DEADLINE = contextvars.ContextVar('public_operation_deadline', default=None)
_HOST_LIMITER = contextvars.ContextVar('batch_host_limiter', default=None)
_READ_LOCKS = {}
_READ_LOCK_GUARD = threading.Lock()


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


def remaining_safe():
    return max(0, (_DEADLINE.get() or time.monotonic() + OP_SECONDS) - time.monotonic())
