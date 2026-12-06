"""Bounded local cache and aggregate state. Default state never stores input data."""
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

OPERATIONS = {'read', 'search', 'video', 'batch', 'doctor', 'route', 'research', 'browser', 'podcast'}
PROVIDERS = {
    'web', 'jina', 'github', 'bilibili', 'papers', 'exa', 'youtube', 'other',
    'open-websearch', 'parallel', 'perplexity', 'tavily', 'brave', 'brave-context', 'valyu', 'serper', 'bocha',
    'twitter-cli', 'xhs-cli', 'bili-cli', 'opencli',
}

# --- derived providers --------------------------------------------------------
# `PROVIDERS` gates two things: which keys land in the metrics counters, and which
# cooldown bucket a call uses.  Anything missing from it is *silently* collapsed
# into `other`, which means (a) every unknown provider shares one cooldown — a 461
# on one platform blocks an unrelated one — and (b) per-provider metrics are lost.
# Measured 2026-10-14: `xhs-api`'s 461 cooldown blocked `weibo-api`, because
# neither name was listed.  So the set is derived from the search registry rather
# than written a second time; adding a platform can no longer orphan this layer.
try:  # pragma: no cover - import guard for unusual loaders
    from . import platform_catalog as _platform_catalog
except ImportError:  # pragma: no cover
    _platform_catalog = None

if _platform_catalog is not None:
    PROVIDERS = PROVIDERS | {p.provider for p in _platform_catalog.PLATFORMS.values() if p.provider}

STATES = {'read_ok', 'fetched_unverified', 'captions', 'routed', 'batch_complete',
          'probe_passed', 'not_tested', 'blocked', 'rate_limited', 'cooldown', 'rejected',
          'network_error', 'network_policy_rejected', 'content_error', 'unsupported_content',
          'unavailable', 'dependency_missing', 'extractor_failed', 'extractor_timeout',
          'subtitles_unavailable', 'output_limit', 'http_error', 'timeout', 'error'}
MAX_COUNT = 10**12
MAX_LATENCY_MS = 120000
MAX_STATE_BYTES = 512 * 1024
MAX_CACHE_FILES = 32
MAX_CACHE_BYTES = 8 * 1024 * 1024
MAX_ITEM_BYTES = 2 * 1024 * 1024
MAX_TTL = 86400
_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_DEPTH = threading.local()


def _root_lock(root: Path) -> threading.RLock:
    key = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(root))))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _safe_unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _metric_key(key):
    bits = key.split(':') if isinstance(key, str) else []
    return len(bits) == 3 and bits[0] in OPERATIONS and bits[1] in PROVIDERS and bits[2] in STATES


def stamp(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


class State:
    def __init__(self, root=None, clock=time.time):
        if root:
            self.root = Path(root)
        elif os.environ.get('XDG_STATE_HOME'):
            self.root = Path(os.environ['XDG_STATE_HOME']) / 'agent-reach-platforms'
        elif os.environ.get('AGENT_REACH_STATE_DIR'):
            self.root = Path(os.environ['AGENT_REACH_STATE_DIR'])
        else:
            self.root = Path.home() / '.local/state/agent-reach-platforms'
        self.clock = clock

    @contextlib.contextmanager
    def locked(self):
        lock_key = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(self.root))))
        depths = getattr(_THREAD_LOCK_DEPTH, 'counts', None)
        if depths is None:
            depths = {}
            _THREAD_LOCK_DEPTH.counts = depths
        with _root_lock(self.root):
            cur_depth = depths.get(lock_key, 0)
            if cur_depth > 0:
                depths[lock_key] = cur_depth + 1
                try:
                    yield
                finally:
                    depths[lock_key] = cur_depth
                return
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = self.root / '.lock'
            depths[lock_key] = 1
            try:
                if os.name == 'nt':
                    with open(lock_path, 'a+b') as handle:
                        handle.seek(0, os.SEEK_END)
                        if handle.tell() == 0:
                            handle.write(b'\0')
                            handle.flush()
                        handle.seek(0)
                        deadline = time.monotonic() + 15.0
                        locked = False
                        while True:
                            try:
                                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                                locked = True
                                break
                            except OSError:
                                if time.monotonic() >= deadline:
                                    raise TimeoutError(f'Timed out locking {lock_path}')
                                time.sleep(0.015)
                        try:
                            yield
                        finally:
                            if locked:
                                with contextlib.suppress(OSError):
                                    handle.seek(0)
                                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    with lock_path.open('a', encoding='utf-8') as handle:
                        os.chmod(handle.name, 0o600)
                        fcntl.flock(handle, fcntl.LOCK_EX)
                        try:
                            yield
                        finally:
                            fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                depths.pop(lock_key, None)

    def _load(self):
        try:
            path = self.root / 'metrics.json'
            if path.stat().st_size > MAX_STATE_BYTES:
                return {'counts': {}, 'cooldowns': {}, 'latency': {}}
            raw = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raw = {}
        counts, cooldowns, latency = {}, {}, {}
        for key, value in raw.get('counts', {}).items() if isinstance(raw, dict) and isinstance(raw.get('counts', {}), dict) else []:
            if _metric_key(key) and type(value) is int and value >= 0:
                counts[key] = min(value, MAX_COUNT)
        for key, value in raw.get('latency', {}).items() if isinstance(raw, dict) and isinstance(raw.get('latency', {}), dict) else []:
            if not _metric_key(key) or not isinstance(value, dict):
                continue
            fields = {name: value.get(name) for name in ('samples', 'total_ms', 'min_ms', 'max_ms')}
            if not all(type(x) is int for x in fields.values()):
                continue
            if (1 <= fields['samples'] <= MAX_COUNT and
                    0 <= fields['min_ms'] <= fields['max_ms'] <= MAX_LATENCY_MS and
                    fields['min_ms'] * fields['samples'] <= fields['total_ms'] <= fields['max_ms'] * fields['samples']):
                latency[key] = fields
        for key, value in raw.get('cooldowns', {}).items() if isinstance(raw, dict) and isinstance(raw.get('cooldowns', {}), dict) else []:
            if key in PROVIDERS and type(value) in (int, float) and self.clock() < value <= self.clock() + MAX_TTL:
                cooldowns[key] = value
        return {'counts': counts, 'cooldowns': cooldowns, 'latency': latency}

    def _write(self, path, obj, *, durable: bool = True):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        fd, name = tempfile.mkstemp(prefix='.write-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
                handle.flush()
                if durable:
                    with contextlib.suppress(OSError):
                        os.fsync(handle.fileno())
            for attempt in range(5):
                try:
                    os.replace(name, path)
                    break
                except PermissionError:
                    if os.name != 'nt' or attempt == 4:
                        raise
                    time.sleep(0.025 * (attempt + 1))
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def record(self, operation, provider, state, elapsed_seconds=None):
        operation = operation if operation in OPERATIONS else 'read'
        provider = provider if provider in PROVIDERS else 'other'
        state = state if state in STATES else 'error'
        with self.locked():
            obj = self._load()
            key = f'{operation}:{provider}:{state}'
            obj['counts'][key] = min(obj['counts'].get(key, 0) + 1, MAX_COUNT)
            if type(elapsed_seconds) in (int, float) and math.isfinite(elapsed_seconds) and elapsed_seconds >= 0:
                elapsed_ms = round(min(elapsed_seconds, MAX_LATENCY_MS / 1000) * 1000)
                values = obj['latency'].setdefault(key, {'samples': 0, 'total_ms': 0,
                                                        'min_ms': elapsed_ms, 'max_ms': elapsed_ms})
                if values['samples'] < MAX_COUNT:
                    values['samples'] += 1
                    values['total_ms'] += elapsed_ms
                    values['min_ms'] = min(values['min_ms'], elapsed_ms)
                    values['max_ms'] = max(values['max_ms'], elapsed_ms)
            self._write(self.root / 'metrics.json', obj, durable=False)

    def cooldown(self, provider, seconds=None):
        provider = provider if provider in PROVIDERS else 'other'
        with self.locked():
            obj = self._load()
            if seconds is not None:
                obj['cooldowns'][provider] = self.clock() + max(1, min(float(seconds), MAX_TTL))
                self._write(self.root / 'metrics.json', obj)
            return max(0, obj['cooldowns'].get(provider, 0) - self.clock())

    @staticmethod
    def cache_key(url, via, kind):
        # Cache complete structured representations, never a paginated rendering.
        return hashlib.sha256(json.dumps(['structured-v2', url, via, kind]).encode()).hexdigest()

    def _files(self):
        cache = self.root / 'cache'
        if not cache.exists():
            return []
        return [p for p in cache.iterdir() if re.fullmatch(r'[a-f0-9]{64}\.json', p.name) and p.is_file() and not p.is_symlink()]

    def _prune(self):
        files = []
        for path in self._files():
            try:
                size = path.stat().st_size
                value = json.loads(path.read_text(encoding='utf-8')) if size <= MAX_ITEM_BYTES else {}
                expiry = value.get('retain_epoch', value.get('expires_epoch', 0))
                if not isinstance(expiry, (int, float)) or expiry <= self.clock():
                    _safe_unlink(path)
                else:
                    files.append((path.stat().st_mtime, size, path))
            except (OSError, ValueError, AttributeError):
                _safe_unlink(path)
        files.sort()
        total = sum(x[1] for x in files)
        while files and (len(files) > MAX_CACHE_FILES or total > MAX_CACHE_BYTES):
            _, size, path = files.pop(0)
            _safe_unlink(path)
            total -= size
        return files

    def get(self, key, ttl, allow_stale=False):
        if not re.fullmatch(r'[a-f0-9]{64}', key):
            return None
        path = self.root / 'cache' / f'{key}.json'
        if not path.exists():
            return None
        with self.locked():
            try:
                if path.is_symlink() or path.stat().st_size > MAX_ITEM_BYTES:
                    return None
                item = json.loads(path.read_text(encoding='utf-8'))
                validated = item.get('validated_epoch', item['fetched_epoch'])
                expiry = min(item['expires_epoch'], validated + ttl)
                stale = self.clock() >= expiry
                if stale and not (allow_stale and item.get('retain_epoch', 0) > self.clock()):
                    if item.get('retain_epoch', expiry) <= self.clock():
                        _safe_unlink(path)
                    return None
                result = item['result']
                if not isinstance(result, dict) or result.get('state') not in {'read_ok', 'fetched_unverified'}:
                    return None
                result.update(cache_hit=not stale, cache_stale=stale,
                              fetched_at=stamp(item['fetched_epoch']), validated_at=stamp(validated),
                              expires_at=stamp(expiry))
                return result
            except (OSError, ValueError, KeyError, TypeError):
                return None

    def put(self, key, result, ttl):
        if not re.fullmatch(r'[a-f0-9]{64}', key):
            return
        with self.locked():
            directory = self.root / 'cache'
            directory.mkdir(exist_ok=True, mode=0o700)
            validated = self.clock()
            fetched = validated
            with contextlib.suppress(ValueError, TypeError, OverflowError):
                original = dt.datetime.fromisoformat(result.get('fetched_at', '')).timestamp()
                if math.isfinite(original) and 0 <= original <= validated:
                    fetched = original
            http = result.get('http', {})
            control = str(http.get('cache_control', '')).lower()
            vary = {x.strip().lower() for x in str(http.get('vary', '')).split(',') if x.strip()}
            cacheable = 'no-store' not in control and vary <= {'accept', 'accept-encoding', 'user-agent'}
            path = directory / f'{key}.json'
            if not cacheable:
                path.unlink(missing_ok=True)
                return {'cache_stored': False, 'expires_at': None}
            lifetime = min(ttl, MAX_TTL)
            age = re.search(r'(?:^|,)\s*max-age\s*=\s*"?(\d+)', control)
            if age:
                apparent_age = 0
                from email.utils import parsedate_to_datetime
                with contextlib.suppress(ValueError, TypeError, OverflowError):
                    apparent_age = max(0, validated - parsedate_to_datetime(http.get('date', '')).timestamp())
                try:
                    current_age = max(apparent_age, max(0, int(http.get('age', '0'))))
                except (ValueError, TypeError, OverflowError):
                    current_age = apparent_age
                lifetime = min(lifetime, max(0, int(age[1]) - current_age))
            if 'no-cache' in control:
                lifetime = 0
            item = {'fetched_epoch': fetched, 'validated_epoch': validated,
                    'expires_epoch': validated + lifetime, 'result': result}
            validators = http.get('etag') or http.get('last_modified')
            if validators and http.get('url') and result.get('source', {}).get('via') == 'direct':
                item['retain_epoch'] = validated + MAX_TTL
            if len(json.dumps(item).encode()) <= MAX_ITEM_BYTES:
                self._write(path, item)
                stored = True
            else:
                path.unlink(missing_ok=True)
                stored = False
            self._prune()
            stored = stored and path.exists()
            return {'cache_stored': stored, 'expires_at': stamp(item['expires_epoch']) if stored else None}

    def delete(self, key):
        if re.fullmatch(r'[a-f0-9]{64}', key):
            with self.locked():
                (self.root / 'cache' / f'{key}.json').unlink(missing_ok=True)

    def clear(self):
        with self.locked():
            files = self._files()
            for path in files:
                path.unlink(missing_ok=True)
            return {'state': 'read_ok', 'removed_entries': len(files)}

    def stats(self):
        with self.locked():
            obj = self._load()
            files = self._prune()
            return {'state': 'read_ok', 'counts': obj['counts'],
                    'latency': {k: {**v, 'mean_ms': round(v['total_ms'] / v['samples'], 2)} for k, v in obj['latency'].items()},
                    'cooldowns': {k: {'expires_at': stamp(v), 'remaining_seconds': round(v - self.clock())} for k, v in obj['cooldowns'].items()},
                    'cache': {'entries': len(files), 'bytes': sum(x[1] for x in files),
                              'max_entries': MAX_CACHE_FILES, 'max_bytes': MAX_CACHE_BYTES},
                    'note': 'Aggregate operation/provider/state counts and bounded millisecond latency only; no individual timings or input data. Content cache requires explicit --cache-ttl; local files use mode 0600.'}
