"""Fallback selection, outcome accounting and response parsing for search providers."""

import concurrent.futures
import contextlib
import contextvars
import json
import re
import time
from .platform_context import Failure, remaining_safe
from .platform_results import _has_matching_rows


def exa_records(obj, *, tool_error):
    tool_error(obj)
    if isinstance(obj, list):
        if any(not isinstance(x, dict) for x in obj):
            raise Failure('content_error', 'Exa result list schema mismatch')
        for row in obj:
            tool_error(row)
        return obj
    if not isinstance(obj, dict):
        raise Failure('content_error', 'Exa result envelope schema mismatch')
    for key in ('structuredContent', 'results', 'data'):
        if key in obj:
            return exa_records(obj[key], tool_error=tool_error)
    blocks = obj.get('content')
    if not isinstance(blocks, list):
        raise Failure('content_error', 'Exa results or text content absent')
    rows = []
    for block in blocks:
        tool_error(block)
        if not isinstance(block, dict) or block.get('type') != 'text':
            continue
        text = block.get('text', '').strip()
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        if decoded is not None:
            rows.extend(exa_records(decoded, tool_error=tool_error))
            continue
        # Exa's public MCP commonly returns Title / URL / Published Date / Text blocks.
        if re.match(r'(?is)^(error|failed|rate.limit|quota|too many requests|unauthorized|forbidden)\b', text) or ('Title:' not in text and re.search(r'(?i)hit .*rate.?limit|quota (?:exceeded|exhausted)|usage limit|too many requests', text)):
            tool_error({'error': text})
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


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CN_SITES = (
    ".cn", "zhihu.com", "weibo.com", "bilibili.com", "xiaohongshu.com",
    "douyin.com", "baidu.com", "v2ex.com", "csdn.net", "juejin.cn",
    "cnblogs.com", "gitee.com", "163.com", "qq.com", "toutiao.com",
)
_BING_CN_SEO_NOISE = ("蜘蛛纸牌", "搜狗输入法", "金山毒霸", "2345网址导航", "360安全卫士")


def _should_use_bing_cn(query: str, language: str | None, site: str | None) -> bool:
    if _CJK_RE.search(query or ""):
        return True
    if language and str(language).strip().lower().startswith("zh"):
        return True
    if site:
        s = str(site).strip().lower().lstrip(".")
        if any(s == dom or s.endswith("." + dom.lstrip(".")) or (dom.startswith(".") and s.endswith(dom)) for dom in _CN_SITES):
            return True
    return False


def _filter_bing_cn_rows(raw: list[dict], query: str) -> list[dict]:
    if not raw:
        return []
    q_low = (query or "").lower()
    cleaned = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "")
        if any(bad in title and bad not in q_low for bad in _BING_CN_SEO_NOISE):
            continue
        cleaned.append(row)
    return cleaned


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


def _search_web_with_fallback(query, *, site=None, after=None, before=None, language=None, limit=5, page=1, official=False, platform=None, headless_only=False, web_search, open_websearch, paid_search, race_engines):
    """Route Tier-0 APIs -> Exa -> [X fast local CLI] -> parallel race -> searxng -> local CLI/OpenCLI."""
    from . import local_cli_fallback, search_registry

    fallback_states = {'cooldown', 'rate_limited', 'unavailable', 'network_error', 'blocked', 'timeout', 'content_error'}
    q_eff = f'{query} site:{site}' if site else query
    engine_failures: dict[str, dict] = {}
    any_clean_empty = False
    local_cli_enabled = local_cli_fallback.is_enabled()

    # Stage 0: Pluggable Tier-0 API-key engines (zero overhead when no API keys exist).
    paid_raw, paid_meta, paid_failures, paid_empty = paid_search(query, site=site, limit=min(limit * page, 50))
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
    # Gate bing-cn RSS to CJK/zh/CN-site queries so English technical queries never fall back to Chinese SEO noise.
    racers_list = [
        ('open-websearch', lambda: open_websearch(query, site=site, limit=min(limit * page, 50)), False),
        ('ddgs', lambda: search_registry.fetch_protocol('engines', q_eff, after=after, before=before, language=language, limit=limit, page=page), True),
    ]
    if _should_use_bing_cn(query, language, site):
        def _fetch_bing_cn_guarded():
            rows_b, extra_b = search_registry.fetch_protocol(
                'bing-cn', q_eff, after=after, before=before, language=language, limit=limit, page=page,
            )
            return _filter_bing_cn_rows(rows_b, query), extra_b

        racers_list.append(('bing-cn', _fetch_bing_cn_guarded, True))
    else:
        engine_failures['bing-cn'] = {'state': 'skipped', 'reason': 'non-CJK query excluded from bing-cn RSS'}
    racers = tuple(racers_list)
    winner, race_failures, race_empty = race_engines(racers, site=site, fallback_states=fallback_states)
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
