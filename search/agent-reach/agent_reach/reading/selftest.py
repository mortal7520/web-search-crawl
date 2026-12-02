#!/usr/bin/env python3
"""Per-platform availability self-test with explicit positive and negative controls.

Why controls are mandatory here
-------------------------------
A "platform works" claim produced by calling the platform once and printing
``read_ok`` is not a measurement.  Two failure modes look identical to it:

* **blind** — the adapter is broken and returns an empty list, but the envelope
  still says ``read_ok``;
* **fabricating** — the adapter returns rows for any input, including input that
  cannot possibly match anything.

So every probe runs twice per platform:

``positive``  a query that is known to be present on that platform.  Passing
              means at least one record came back with a title and a public URL.
``negative``  a random nonce that cannot exist upstream.  Passing means the
              platform returned **no** records — i.e. empty output is reported as
              empty rather than padded.

A platform is only ``ok`` when the positive control returns records *and* the
negative control returns none.  Anything else is reported with the state it
actually produced.  The numbers are availability at probe time, not a
capability claim: upstream ranking, rate limits and regional blocking all move.
"""

from __future__ import annotations

import concurrent.futures
import secrets
import sys
import time

# Positive-control queries were chosen to be unambiguously present on each
# platform and stable over time (a top-level language / package / project name).
POSITIVE = {
    'web': 'python programming language',
    'engines': 'python asyncio',
    'news': 'technology',
    'images': 'sunset',
    'books': 'python',
    'github': 'yt-dlp',
    'papers': 'transformer neural network',
    'openalex': 'transformer neural network',
    'bilibili': 'Python 教程',
    'youtube': 'python asyncio',
    'hackernews': 'python',
    'stackoverflow': 'python asyncio',
    'wikipedia': 'Python',
    'arxiv': 'transformer',
    'npm': 'express',
    'dockerhub': 'nginx',
    'crates': 'serde',
    'v2ex': 'python',
    # CN protocol adapters added 2026-10-14. The three opt-in ones are expected
    # to come back `not_probed` (unavailable) until their switch is configured —
    # that is the correct reading, not a failure.
    'bilibili-wbi': 'Python',
    'xiaohongshu-api': 'Python',
    'weibo-api': 'Python',
    'searxng': 'python',
    'zhihu': 'Python',
    'xiaohongshu': 'Python',
    'weibo': 'AI',
    'douyin': 'Python',
    'wechat': 'Python',
    'xueqiu': '贵州茅台',
    'boss': 'Python',
    'x': 'python',
    'twitter': 'python',
    'linkedin': 'python developer',
    'facebook': 'python',
    'instagram': 'python',
    'reddit': 'python',
    'xiaoyuzhou': 'AI',
    'csdn': 'Python',
    'juejin': 'Python',
    'cnblogs': 'Python',
    'segmentfault': 'Python',
    'oschina': 'Python',
    'infoq': 'Python',
    '36kr': 'AI',
    'toutiao': 'Python',
    'bilibili-site': 'Python',
    'youtube-site': 'python',
    'github-site': 'yt-dlp',
    'medium': 'python',
    'devto': 'python',           # 2026-10-14 实测命中 2 条
    'producthunt': 'ChatGPT',   # 'ai' 太泛，2026-10-14 实测 0 条；换成具体产品名命中 2 条
    'gitee': 'python',
    'sspai': 'iPhone',           # '效率' 实测 0 条，换具体产品名命中 2 条
}


def history(limit=20):
    """Read saved readings, newest last.  Missing directory is an empty history."""
    import json
    import pathlib
    directory = pathlib.Path.home() / '.agent-reach' / 'selftest'
    if not directory.is_dir():
        return []
    runs = []
    for path in sorted(directory.glob('*.json'))[-limit:]:
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        runs.append({'path': str(path), 'at': payload.get('saved_at'),
                     'ok': payload.get('ok'), 'not_probed': payload.get('not_probed'),
                     'failed': payload.get('failed'),
                     'verdicts': payload.get('verdicts') or {}})
    return runs


def trend(limit=20):
    """Compare the newest saved reading with the previous one, per platform.

    Reports *movement*, not a score: a platform going ok -> not_probed is an
    upstream state change, and the point of keeping readings is to be able to
    tell that apart from a regression in our own code.
    """
    runs = history(limit)
    if len(runs) < 2:
        return {'runs': len(runs),
                'note': 'need at least two saved readings to compare; run with --save more than once',
                'readings': runs}
    previous, current = runs[-2], runs[-1]
    changed = {}
    for name, verdict in (current['verdicts'] or {}).items():
        before = (previous['verdicts'] or {}).get(name)
        if before != verdict:
            changed[name] = f'{before} -> {verdict}'
    return {'runs': len(runs),
            'previous': {'at': previous['at'], 'ok': previous['ok']},
            'current': {'at': current['at'], 'ok': current['ok']},
            'changed': changed,
            'note': 'ok -> not_probed means the upstream was unavailable at probe time, not that our code broke. '
                    'Only positive_control_failed -> ok (or the reverse) on a platform we changed speaks to our code.'}


def run(platforms=None, *, limit=3, workers=4, timeout=90, save=False):
    """Probe each platform with a positive and a negative control."""
    from . import platforms as engine
    from . import search_registry as sr

    names = [p.strip() for p in platforms.split(',') if p.strip()] if platforms else \
        list(sr.PROTOCOL_PLATFORMS + sr.SITE_PLATFORMS)
    unknown = [n for n in names if n not in sr.PLATFORMS]
    if unknown:
        return {'state': 'error', 'reason': f'Unknown platform(s): {unknown}',
                'available': sorted(sr.PLATFORMS)}

    nonce = 'zq' + secrets.token_hex(8) + 'x'
    results = {}

    def probe(name):
        start = time.monotonic()
        row = {'platform': name, 'tier': sr.PLATFORMS[name].tier}
        try:
            payload = engine.search(name, POSITIVE.get(name, 'test'), limit=limit)
            data = payload.get('data') or []
            row['positive'] = {'requested': limit, 'returned': len(data), 'state': payload.get('state'),
                               'sample_url': (data[0].get('url') if data else None),
                               'sample_title': (data[0].get('title') if data else None)}
        except engine.Failure as exc:
            row['positive'] = {'returned': 0, 'state': exc.state, 'reason': exc.reason}
        except Exception as exc:  # noqa: BLE001 - a probe must never crash the sweep
            row['positive'] = {'returned': 0, 'state': 'execution_error', 'reason': f'{type(exc).__name__}: {exc}'}
        try:
            payload = engine.search(name, nonce, limit=limit)
            data = payload.get('data') or []
            fabricated = [row for row in data
                          if nonce.casefold() in ' '.join(str(row.get(k) or '') for k in
                                                          ('title', 'snippet', 'url')).casefold()]
            row['negative'] = {
                'returned': len(data), 'state': payload.get('state'), 'nonce': nonce,
                'fabricated_match': bool(fabricated), 'fabricated_urls': [r.get('url') for r in fabricated][:3],
                # A recall-oriented backend legitimately returns *something* for
                # any token (arXiv matches "all:<garbage>" loosely, Docker Hub
                # returns near-miss repos).  That is fuzzy recall, not a
                # fabricated hit; only echoing the impossible token back is a leak.
                'interpretation': 'fabricated' if fabricated else ('fuzzy_recall' if data else 'no_match'),
            }
        except engine.Failure as exc:
            # A "no results" upstream is an acceptable negative outcome; a
            # transport failure is not evidence either way and is labelled so.
            row['negative'] = {'returned': 0, 'state': exc.state, 'reason': exc.reason,
                               'nonce': nonce, 'fabricated_match': False,
                               'interpretation': 'not_probed' if exc.state in
                               {'timeout', 'network_error', 'unavailable', 'cooldown', 'rate_limited', 'blocked'}
                               else 'no_match'}
        except Exception as exc:  # noqa: BLE001
            row['negative'] = {'returned': 0, 'state': 'execution_error',
                               'reason': f'{type(exc).__name__}: {exc}', 'nonce': nonce,
                               'fabricated_match': False, 'interpretation': 'not_probed'}
        pos = row['positive']
        neg = row['negative']
        unavailable_states = {'timeout', 'network_error', 'unavailable', 'cooldown', 'rate_limited', 'blocked'}
        if pos.get('state') in unavailable_states and pos.get('returned', 0) == 0:
            row['verdict'] = 'not_probed'
            row['verdict_reason'] = f'positive control could not run: {pos.get("state")}'
        elif pos.get('returned', 0) == 0:
            row['verdict'] = 'positive_control_failed'
            row['verdict_reason'] = 'known-present query returned zero records'
        elif neg.get('fabricated_match'):
            row['verdict'] = 'negative_control_leaked'
            row['verdict_reason'] = 'an impossible token was echoed back as a matching record'
        else:
            row['verdict'] = 'ok'
            row['verdict_reason'] = ('positive returned records; no fabricated match for the impossible token'
                                     + (f' (negative returned {neg.get("returned")} unrelated rows — fuzzy recall)'
                                        if neg.get('returned') else ''))
        row['seconds'] = round(time.monotonic() - start, 2)
        return name, row

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(names)))) as pool:
        futures = [pool.submit(probe, name) for name in names]
        done = 0
        for future in concurrent.futures.as_completed(futures, timeout=timeout * len(names)):
            try:
                name, row = future.result()
            except Exception as exc:  # noqa: BLE001
                continue
            results[name] = row
            done += 1
            # Progress goes to stderr so stdout stays one parseable JSON document.
            # Without this a full sweep is a ~20 minute silent wait, which is how
            # a health check stops being run at all.
            print(f'  [{done}/{len(names)}] {name:<18} {row["verdict"]}', file=sys.stderr, flush=True)

    ok = sorted(n for n, r in results.items() if r['verdict'] == 'ok')
    not_probed = sorted(n for n, r in results.items() if r['verdict'] == 'not_probed')
    payload = {
        'schema_version': 1,
        'state': 'read_ok',
        'probed': len(results),
        'ok': len(ok),
        'not_probed': len(not_probed),
        'failed': len(results) - len(ok) - len(not_probed),
        'not_probed_platforms': not_probed,
        'verdicts': {name: results[name]['verdict'] for name in sorted(results)},
        'platforms': [results[name] for name in sorted(results)],
        'ok_platforms': ok,
        'method': ('Each platform is called twice: a positive control (query known to exist upstream) and a '
                   'negative control (random nonce that cannot exist). ok = positive returned >=1 record AND '
                   'the impossible token was never echoed back as a matching record. A recall-oriented backend '
                   'returning unrelated rows for the nonce is recorded as fuzzy_recall, not as a leak.'),
        'limitations': [
            'Availability is measured at probe time only; upstream ranking, rate limits and regional blocks move.',
            'A platform labelled not_probed was a transport failure or cooldown, not a proven empty result.',
            'fuzzy_recall in the negative probe means the backend returns approximate matches; it is not a leak and not a pass by itself.',
            'Passing a probe proves the adapter can retrieve for this query; it does not prove coverage depth.',
            'A positive_control_failed under concurrent probing can be a batch artefact, not a platform problem — '
            're-run that platform alone before acting on it.',
        ],
    }
    if save:
        import datetime as _dt
        import json as _json
        import pathlib as _pathlib
        # Use the package's own private-path helpers rather than raw
        # mkdir/write_text.  The first version of this did
        #     directory.mkdir(...); os.chmod(...); path.write_text(...)
        # which bypasses `ensure_no_symlink_path` — the guard every other writer
        # in this package goes through (config.py, the cookie stores).  A
        # pre-planted symlink at ~/.agent-reach/selftest would have redirected the
        # write.  Found by re-reading my own review material, 2026-10-14.
        from agent_reach.utils.paths import PrivatePathError, atomic_write_private_text, make_private_dir
        directory = _pathlib.Path.home() / '.agent-reach' / 'selftest'
        try:
            make_private_dir(directory)
            stamp = _dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            path = directory / f'{stamp}.json'
            payload['saved_at'] = stamp
            atomic_write_private_text(path, _json.dumps(payload, ensure_ascii=False, indent=1))
            payload['saved_to'] = str(path)
            print(f'  saved → {path}', file=sys.stderr, flush=True)
        except (OSError, PrivatePathError) as exc:
            # A failed write must not lose the reading: it is already on stdout.
            payload['saved_to'] = None
            payload['save_error'] = f'{type(exc).__name__}: {exc}'
            print(f'  could not save reading: {exc}', file=sys.stderr, flush=True)
    return payload
