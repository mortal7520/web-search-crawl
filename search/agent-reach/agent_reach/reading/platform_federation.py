"""Federated search and batch operations using the public reader and search adapters."""

from collections import deque
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import shutil
import threading
import time
from urllib.parse import urlsplit
import feedparser
from ..utils.text import scrub_url_credentials
from .platform_context import (
    _DEADLINE,
    _HOST_LIMITER,
    MAX_WORKERS,
    OP_SECONDS,
    MAX_BATCH,
    HostLimiter,
    Failure,
    operation,
    remaining,
    public_url,
)
from .platform_results import (
    canonical_result_url,
    failure_result,
)


def search_all(query, *, platforms=None, after=None, before=None, language=None, limit=5, official=False,
               workers=MAX_WORKERS, budget=OP_SECONDS, rerank=False, dedup=False, search_one, package_dir):
    from . import search_registry
    if platforms:
        chosen = list(platforms)
    elif not os.environ.get('PYTEST_CURRENT_TEST') and os.environ.get('WSC_FEDERATED_FULL') != '1':
        try:
            import sys as _sys
            repo_root = str(package_dir.parents[3])
            if repo_root not in _sys.path and (package_dir.parents[3] / 'wsc').is_dir():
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
                futures = {pool.submit(search_one, name, query, after=after, before=before, language=language,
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


def run_research(plan, *, read, search, record_operation):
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


def read_podcast(url, *, previous=None, shownotes=False, limit=20, now, fetch, read, record_operation):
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


def batch(urls, *, workers=4, via='direct', kind='auto', max_chars=24000, offset=0, cache_ttl=0, format='text', section=None, per_host=2, browser_options=None, read, record_operation):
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


def probe(entry, *, now, read, search, video):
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


def doctor(live=False, only=None, *, now, entries, probe):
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
