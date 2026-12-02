#!/usr/bin/env python3
"""Automatic local CLI and read-only OpenCLI fallback engines for agent_reach.

Design constraints:
- Hermetic under pytest (`PYTEST_CURRENT_TEST` disables fallback unless opted in via
  `WSC_LOCAL_CLI_FALLBACK=1`).
- Read-only enforcement: OpenCLI discovery only indexes commands with
  `name == "search"` and `access == "read"`.
- LinkedIn safety: `linkedin`, `linkedin-learning`, and `linkedin.com` are
  hard-blocked from automatic CLI/OpenCLI invocation.
- Honest identity: authenticated local CLIs tag `identity="authenticated_local_cli"`.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from ..utils.text import scrub_url_credentials

_ENV_FALSE = frozenset({'0', 'false', 'no', 'off'})
_BLOCKED_OPENCLI_SITES = frozenset({'linkedin', 'linkedin-learning'})
_BLOCKED_DOMAINS = frozenset({'linkedin.com'})
_SKIPPED_WEB_SITE_DOMAINS = frozenset({
    'google.com',
    'yahoo.com',
    'bing.com',
    'duckduckgo.com',
    'brave.com',
    'search.brave.com',
    'baidu.com',
})

_OPENCLI_ALIAS_MAP = {
    'x': 'twitter',
    'twitter': 'twitter',
    'wechat': 'weixin',
    'bilibili-site': 'bilibili',
    'bilibili-wbi': 'bilibili',
    'youtube-site': 'youtube',
    'zhihu': 'zhihu',
    'xiaohongshu': 'xiaohongshu',
    'weibo': 'weibo',
    'douyin': 'douyin',
    'xueqiu': 'xueqiu',
    'boss': 'boss',
    'reddit': 'reddit',
    '36kr': '36kr',
    'medium': 'medium',
    'gitee': 'gitee',
    'facebook': 'facebook',
    'instagram': 'instagram',
    'bilibili': 'bilibili',
    'youtube': 'youtube',
    'hackernews': 'hackernews',
    'stackoverflow': 'stackoverflow',
    'wikipedia': 'wikipedia',
    'arxiv': 'arxiv',
    'npm': 'npm',
    'dockerhub': 'dockerhub',
    'crates': 'crates',
    'openalex': 'openalex',
    'pubmed': 'pubmed',
    'wikidata': 'wikidata',
}

_MANIFEST_CACHE: tuple[str, int | None, dict[str, dict[str, Any]]] | None = None
_RECOVERABLE_STATES = frozenset({
    'cooldown', 'rate_limited', 'unavailable', 'network_error', 'blocked', 'timeout', 'content_error',
})


def _app_root() -> Path:
    return Path(os.environ.get('WSC_APP_ROOT', r'D:\Apps\WebSearchCrawl'))


def _src_root() -> Path:
    custom = os.environ.get('WSC_SRC_ROOT', '').strip()
    if custom:
        return Path(custom)
    # local_cli_fallback.py -> reading -> agent_reach -> search/agent-reach -> repo root
    cand = Path(__file__).resolve().parents[4]
    if (cand / 'scripts' / 'opencli_wrapper.py').is_file():
        return cand
    return Path(r'D:\workspace\web-search-crawl')


def _manifest_path() -> Path:
    override = os.environ.get('WSC_OPENCLI_MANIFEST', '').strip()
    if override:
        return Path(override)
    return _app_root() / 'node-tools' / 'node_modules' / '@jackwener' / 'opencli' / 'cli-manifest.json'


def is_enabled() -> bool:
    """Return True when local CLI fallback may execute."""
    flag = os.environ.get('WSC_LOCAL_CLI_FALLBACK', '').strip().lower()
    if flag in _ENV_FALSE:
        return False
    if os.environ.get('PYTEST_CURRENT_TEST') and flag != '1':
        return False
    if flag == '1':
        return True
    app_bin = _app_root() / 'bin'
    if app_bin.is_dir():
        return True
    return any(shutil.which(cmd) for cmd in ('twitter', 'xhs', 'bili', 'opencli'))


def allow_browser_fallback() -> bool:
    """Return True unless browser-backed OpenCLI fallback is explicitly disabled."""
    flag = os.environ.get('WSC_LOCAL_CLI_ALLOW_BROWSER', '').strip().lower()
    return flag not in _ENV_FALSE


def _norm_host(host: str | None) -> str:
    h = str(host or '').strip().lower().rstrip('.')
    if h.startswith('www.'):
        h = h[4:]
    return h


def _is_blocked_domain(site: str | None) -> bool:
    h = _norm_host(site)
    if not h:
        return False
    return any(h == b or h.endswith('.' + b) for b in _BLOCKED_DOMAINS)


def _load_opencli_search_manifest() -> dict[str, dict[str, Any]]:
    """Load and cache read-only OpenCLI `search` command descriptors (excluding LinkedIn)."""
    global _MANIFEST_CACHE
    path = _manifest_path()
    path_key = str(path)
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return {}
    if _MANIFEST_CACHE and _MANIFEST_CACHE[0] == path_key and _MANIFEST_CACHE[1] == mtime_ns:
        return _MANIFEST_CACHE[2]
    try:
        items = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    index: dict[str, dict[str, Any]] = {}
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            if entry.get('name') != 'search':
                continue
            if entry.get('access') != 'read':
                continue
            site_name = str(entry.get('site') or '').strip().lower()
            if not site_name or site_name in _BLOCKED_OPENCLI_SITES:
                continue
            if _is_blocked_domain(entry.get('domain')):
                continue
            index[site_name] = entry
    _MANIFEST_CACHE = (path_key, mtime_ns, index)
    return index


def resolve_opencli_site(platform: str, site: str | None = None) -> tuple[str, dict[str, Any]] | None:
    """Resolve an `agent-reach` platform or explicit `--site` domain to a safe OpenCLI search entry."""
    pid = str(platform or '').strip().lower()
    if pid in _BLOCKED_OPENCLI_SITES or _is_blocked_domain(site):
        return None
    manifest = _load_opencli_search_manifest()
    if not manifest:
        return None

    if pid and pid != 'web':
        mapped = _OPENCLI_ALIAS_MAP.get(pid)
        if not mapped or mapped in _BLOCKED_OPENCLI_SITES:
            return None
        entry = manifest.get(mapped)
        return (mapped, entry) if entry is not None else None

    if pid == 'web' and site:
        s_host = _norm_host(site)
        if not s_host or _is_blocked_domain(s_host) or s_host in _SKIPPED_WEB_SITE_DOMAINS:
            return None
        for site_name, entry in manifest.items():
            m_host = _norm_host(entry.get('domain'))
            if not m_host:
                continue
            if s_host == m_host or s_host.endswith('.' + m_host) or m_host.endswith('.' + s_host):
                return site_name, entry
    return None


def _python_exe() -> str:
    venv_py = _app_root() / 'venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if venv_py.is_file():
        return str(venv_py)
    import sys
    return sys.executable


def _resolve_twitter_cmd() -> list[str] | None:
    wrapper = _src_root() / 'scripts' / 'twitter_wrapper.py'
    if wrapper.is_file():
        return [_python_exe(), str(wrapper)]
    exe = _app_root() / 'bin' / ('twitter.exe' if os.name == 'nt' else 'twitter')
    if exe.is_file():
        return [str(exe)]
    found = shutil.which('twitter')
    return [found] if found else None


def _resolve_bin_cli(name: str) -> list[str] | None:
    suffix = '.exe' if os.name == 'nt' else ''
    for root_sub in (_app_root() / 'bin', _app_root() / 'venv' / ('Scripts' if os.name == 'nt' else 'bin')):
        cand = root_sub / f'{name}{suffix}'
        if cand.is_file():
            return [str(cand)]
    found = shutil.which(name)
    return [found] if found else None


def _resolve_opencli_cmd() -> list[str] | None:
    wrapper = _src_root() / 'scripts' / 'opencli_wrapper.py'
    if wrapper.is_file():
        return [_python_exe(), str(wrapper)]
    if shutil.which('opencli') or (_app_root() / 'node-tools' / 'node_modules' / '@jackwener' / 'opencli' / 'dist' / 'src' / 'main.js').is_file():
        return ['opencli']
    return None


def _extract_json_payload(stdout: str) -> Any:
    txt = str(stdout or '').strip()
    if not txt:
        raise ValueError('empty stdout')
    with contextlib.suppress(ValueError):
        return json.loads(txt)
    first_obj = txt.find('{')
    first_arr = txt.find('[')
    candidates = [idx for idx in (first_obj, first_arr) if idx != -1]
    if not candidates:
        raise ValueError('no JSON payload found')
    start = min(candidates)
    if txt[start] == '[':
        end = txt.rfind(']')
    else:
        end = txt.rfind('}')
    if end <= start:
        raise ValueError('unterminated JSON payload')
    return json.loads(txt[start:end + 1])


def _clean_xhs_url(raw_url: str | None = None, note_id: str | None = None) -> str | None:
    """Return a clean public xiaohongshu URL without `xsec_token` / `xsec_source` query credentials."""
    if note_id:
        nid = str(note_id).strip()
        if nid and re.fullmatch(r'[A-Za-z0-9_-]{8,64}', nid):
            return f'https://www.xiaohongshu.com/explore/{quote(nid, safe="")}'
    raw = str(raw_url or '').strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return None
    safe_q = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith('xsec_') and 'token' not in k.lower()
    ]
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or '/', urlencode(safe_q), ''))


def _extract_bvid(record: dict[str, Any]) -> str | None:
    for key in ('bvid', 'id'):
        val = str(record.get(key) or '').strip()
        if re.fullmatch(r'BV[0-9A-Za-z]{6,20}', val):
            return val
    url = str(record.get('url') or '').strip()
    m = re.search(r'\b(BV[0-9A-Za-z]{6,20})\b', url)
    return m.group(1) if m else None


def _run_local_json(cmd: list[str], *, engine_label: str) -> Any:
    from .platforms import Failure, run_command

    code, output, stderr = run_command(cmd)
    try:
        payload = _extract_json_payload(output)
    except ValueError:
        snippet = scrub_url_credentials((output + ' ' + stderr).strip())[:180]
        state = 'unavailable' if code else 'content_error'
        raise Failure(state, f'{engine_label} returned non-JSON output: {snippet}') from None
    if isinstance(payload, dict) and payload.get('ok') is False:
        err = payload.get('error')
        if isinstance(err, dict):
            msg = err.get('message') or err.get('code') or str(err)
        else:
            msg = str(err or payload.get('message') or 'command reported failure')
        low = msg.casefold()
        state = 'rate_limited' if any(t in low for t in ('429', 'rate limit', 'too many')) else 'unavailable'
        raise Failure(state, f'{engine_label} error: {scrub_url_credentials(msg)[:180]}')
    if code != 0 and not (isinstance(payload, dict) and payload.get('ok') is True):
        snippet = scrub_url_credentials((stderr or output).strip())[:180]
        raise Failure('unavailable', f'{engine_label} exited {code}: {snippet}')
    return payload


def run_twitter_cli(
    query: str,
    *,
    after: str | None = None,
    before: str | None = None,
    language: str | None = None,
    limit: int = 5,
    page: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Search X/Twitter using the local headless `twitter-cli` + saved X session."""
    from .platforms import Failure

    base = _resolve_twitter_cmd()
    if not base:
        raise Failure('unavailable', 'twitter CLI binary is unavailable')
    count = max(1, min(int(limit) * int(page), 50))
    cmd = [*base, 'search', '-n', str(count), '--json']
    if language:
        cmd.extend(['--lang', str(language)])
    if after:
        cmd.extend(['--since', str(after)])
    if before:
        cmd.extend(['--until', str(before)])
    cmd.extend(['--', str(query)])

    payload = _run_local_json(cmd, engine_label='twitter-cli')
    items = payload.get('data') if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise Failure('content_error', 'twitter-cli response schema mismatch')

    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        tid = str(item.get('id') or '').strip()
        if not tid:
            continue
        author_obj = item.get('author') if isinstance(item.get('author'), dict) else {}
        screen = str(author_obj.get('screenName') or '').strip()
        url = f'https://x.com/{screen}/status/{tid}' if screen else f'https://x.com/i/status/{tid}'
        raw_text = str(item.get('text') or '').strip()
        article_title = str(item.get('articleTitle') or '').strip()
        first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), '')
        if article_title:
            title = f'@{screen}: {article_title}' if screen else article_title
        elif first_line:
            title = f'@{screen}: {first_line[:110]}' if screen else first_line[:110]
        else:
            title = f'@{screen} status {tid}' if screen else f'X status {tid}'
        metrics = item.get('metrics') if isinstance(item.get('metrics'), dict) else {}
        stat_parts = []
        for mk, lbl in (('likes', 'likes'), ('retweets', 'rt'), ('views', 'views'), ('bookmarks', 'bm')):
            if metrics.get(mk) is not None:
                stat_parts.append(f'{lbl}={metrics[mk]}')
        snippet = raw_text
        if article_title and article_title not in snippet:
            snippet = f'[Article: {article_title}] {snippet}'.strip()
        if stat_parts:
            snippet = f'{snippet} [{" ".join(stat_parts)}]'.strip()
        row: dict[str, Any] = {
            'title': title,
            'url': url,
            'snippet': snippet[:2000],
            'published': item.get('createdAtISO') or item.get('createdAtLocal') or None,
        }
        if screen:
            row['author'] = f'@{screen}'
        if item.get('lang') and item.get('lang') != 'zxx':
            row['language'] = item['lang']
        rows.append(row)

    start_idx = (max(1, int(page)) - 1) * max(1, int(limit))
    paged_rows = rows[start_idx:start_idx + int(limit)]
    return paged_rows, {
        'provider': 'twitter-cli',
        'engine': 'twitter-cli (local-cli fallback)',
        'fallback_type': 'local_cli',
        'auth_mode': 'local_cli_authenticated',
        'identity': 'authenticated_local_cli',
        'already_paged': True,
        'extra_allowed_domains': ('x.com', 'twitter.com'),
    }


def run_xhs_cli(
    query: str,
    *,
    limit: int = 5,
    page: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Search Xiaohongshu using local headless `xhs.exe` + saved cookies."""
    from .platforms import Failure

    base = _resolve_bin_cli('xhs')
    if not base:
        raise Failure('unavailable', 'xhs CLI binary is unavailable')
    cmd = [*base, 'search', '--page', str(max(1, int(page))), '--json', '--', str(query)]
    payload = _run_local_json(cmd, engine_label='xhs-cli')
    data = payload.get('data') if isinstance(payload, dict) else {}
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise Failure('content_error', 'xhs-cli response schema mismatch')

    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        nid = str(item.get('id') or '').strip()
        card = item.get('note_card') if isinstance(item.get('note_card'), dict) else {}
        url = _clean_xhs_url(item.get('url'), nid)
        title = str(card.get('display_title') or item.get('title') or '').strip()
        user_obj = card.get('user') if isinstance(card.get('user'), dict) else {}
        nick = str(user_obj.get('nickname') or user_obj.get('nick_name') or '').strip()
        if not title and nick:
            title = f'{nick} 的小红书笔记 {nid}'
        if not url or not title:
            continue
        interact = card.get('interact_info') if isinstance(card.get('interact_info'), dict) else {}
        stats = []
        for fk, lbl in (('liked_count', '点赞'), ('collected_count', '收藏'), ('comment_count', '评论')):
            if interact.get(fk) is not None and str(interact.get(fk)) != '':
                stats.append(f'{lbl} {interact[fk]}')
        snippet_parts = []
        if nick:
            snippet_parts.append(f'作者: {nick}')
        if stats:
            snippet_parts.append(' '.join(stats))
        pub_date = None
        for tag in (card.get('corner_tag_info') or []):
            if isinstance(tag, dict) and tag.get('type') == 'publish_time':
                pub_text = str(tag.get('text') or '').strip()
                if re.match(r'\d{4}-\d{2}-\d{2}$', pub_text):
                    pub_date = pub_text
                elif pub_text:
                    snippet_parts.append(pub_text)
        row: dict[str, Any] = {
            'title': title,
            'url': url,
            'snippet': ' | '.join(snippet_parts),
            'published': pub_date,
        }
        if nick:
            row['author'] = nick
        rows.append(row)

    return rows[:int(limit)], {
        'provider': 'xhs-cli',
        'engine': 'xhs-cli (local-cli fallback)',
        'fallback_type': 'local_cli',
        'auth_mode': 'local_cli_authenticated',
        'identity': 'authenticated_local_cli',
        'already_paged': True,
    }


def run_bili_cli(
    query: str,
    *,
    limit: int = 5,
    page: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Search Bilibili videos via isolated `bili.exe`."""
    from .platforms import Failure

    base = _resolve_bin_cli('bili')
    if not base:
        raise Failure('unavailable', 'bili CLI binary is unavailable')
    count = max(1, min(int(limit), 50))
    cmd = [*base, 'search', '--type', 'video', '--page', str(max(1, int(page))), '-n', str(count), '--json', '--', str(query)]
    payload = _run_local_json(cmd, engine_label='bili-cli')
    items = payload.get('data') if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise Failure('content_error', 'bili-cli response schema mismatch')

    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        bvid = _extract_bvid(item)
        title = str(item.get('title') or '').strip()
        if not bvid or not title:
            continue
        author = str(item.get('author') or '').strip()
        duration = str(item.get('duration') or '').strip()
        play = item.get('play')
        snip_parts = []
        if author:
            snip_parts.append(f'UP主: {author}')
        if play is not None:
            snip_parts.append(f'播放: {play}')
        if duration:
            snip_parts.append(f'时长: {duration}')
        row: dict[str, Any] = {
            'title': title,
            'bvid': bvid,
            'url': f'https://www.bilibili.com/video/{quote(bvid, safe="")}',
            'snippet': ' | '.join(snip_parts),
        }
        if author:
            row['author'] = author
        if duration:
            row['duration'] = duration
        rows.append(row)

    return rows[:int(limit)], {
        'provider': 'bili-cli',
        'engine': 'bili-cli (local-cli fallback)',
        'fallback_type': 'local_cli',
        'auth_mode': 'local_cli_public',
        'already_paged': True,
    }


def _opencli_normalize_row(site_name: str, rec: dict[str, Any]) -> dict[str, Any] | None:
    if site_name == 'xiaohongshu':
        url = _clean_xhs_url(rec.get('url'), rec.get('id'))
        title = str(rec.get('title') or '').strip()
        author = str(rec.get('author') or '').strip()
        snip_parts = [p for p in (f'作者: {author}' if author else '', f"点赞 {rec['likes']}" if rec.get('likes') is not None else '') if p]
        if not url or not title:
            return None
        row: dict[str, Any] = {'title': title, 'url': url, 'snippet': ' | '.join(snip_parts), 'published': rec.get('published_at')}
        if author:
            row['author'] = author
        return row

    if site_name == 'bilibili':
        bvid = _extract_bvid(rec)
        title = str(rec.get('title') or '').strip()
        if not bvid or not title:
            return None
        author = str(rec.get('author') or '').strip()
        snip = str(rec.get('desc') or '').strip()
        if author and author not in snip:
            snip = f'{author} | {snip}'.strip(' |')
        row = {
            'title': title,
            'bvid': bvid,
            'url': f'https://www.bilibili.com/video/{quote(bvid, safe="")}',
            'snippet': snip[:2000],
            'published': rec.get('pubdate_ts'),
        }
        if author:
            row['author'] = author
        if rec.get('duration'):
            row['duration'] = rec['duration']
        return row

    if site_name == 'twitter':
        tid = str(rec.get('id') or '').strip()
        url = str(rec.get('url') or '').strip() or (f'https://x.com/i/status/{tid}' if tid else '')
        author = str(rec.get('author') or '').strip()
        text = str(rec.get('text') or '').strip()
        title = f'{author}: {text[:100]}'.strip(': ') if text else f'{author or "X"} status {tid}'.strip()
        if not url or not title:
            return None
        row = {'title': title, 'url': url, 'snippet': text[:2000], 'published': rec.get('created_at')}
        if author:
            row['author'] = author
        return row

    if site_name == 'douyin':
        title = str(rec.get('desc') or rec.get('title') or '').strip()
        url = str(rec.get('url') or '').strip()
        author = str(rec.get('author') or '').strip()
        if not title or not url:
            return None
        snip_parts = [f'作者: {author}'] if author else []
        for fk, lbl in (('likes', '点赞'), ('comments', '评论'), ('plays', '播放')):
            if rec.get(fk) is not None:
                snip_parts.append(f'{lbl} {rec[fk]}')
        row = {'title': title[:160], 'url': url, 'snippet': ' | '.join(snip_parts)}
        if author:
            row['author'] = author
        return row

    if site_name == 'xueqiu':
        sym = str(rec.get('symbol') or '').strip()
        name = str(rec.get('name') or '').strip()
        title = f'{name} ({sym})'.strip() if name and sym else (name or sym)
        url = str(rec.get('url') or '').strip()
        if not title or not url:
            return None
        snip = f"{rec.get('exchange', '')} price={rec.get('price', '')} chg={rec.get('changePercent', '')}".strip()
        return {'title': title, 'url': url, 'snippet': snip}

    if site_name == 'boss':
        title = ' - '.join(p for p in (str(rec.get('name') or '').strip(), str(rec.get('company') or '').strip(), str(rec.get('salary') or '').strip()) if p)
        url = str(rec.get('url') or '').strip()
        if not title or not url:
            return None
        snip = ' | '.join(str(rec.get(k) or '').strip() for k in ('area', 'experience', 'degree') if rec.get(k))
        return {'title': title, 'url': url, 'snippet': snip}

    title = ''
    for tk in ('title', 'name', 'desc', 'label', 'image', 'text', 'question'):
        val = rec.get(tk)
        if val is not None and str(val).strip():
            title = str(val).strip()
            break
    url = str(rec.get('url') or rec.get('href') or rec.get('link') or '').strip()
    if not url:
        if site_name == 'hackernews' and rec.get('id'):
            url = f"https://news.ycombinator.com/item?id={quote(str(rec['id']).strip(), safe='')}"
        elif site_name == 'stackoverflow' and rec.get('id'):
            url = f"https://stackoverflow.com/questions/{quote(str(rec['id']).strip(), safe='')}"
        elif site_name == 'pubmed' and rec.get('pmid'):
            url = f"https://pubmed.ncbi.nlm.nih.gov/{quote(str(rec['pmid']).strip(), safe='')}/"
        elif site_name == 'arxiv' and rec.get('id'):
            url = f"https://arxiv.org/abs/{quote(str(rec['id']).strip(), safe='')}"
        elif site_name == 'wikidata' and rec.get('qid'):
            url = f"https://www.wikidata.org/wiki/{quote(str(rec['qid']).strip(), safe='')}"
        elif site_name == 'youtube' and rec.get('video_id'):
            url = f"https://www.youtube.com/watch?v={quote(str(rec['video_id']).strip(), safe='')}"
    if not title or not url:
        return None
    snippet = ''
    for sk in ('snippet', 'summary', 'description', 'selftext', 'text', 'desc', 'bio'):
        val = rec.get(sk)
        if val is not None and str(val).strip():
            snippet = str(val).strip()
            break
    published = None
    for pk in ('published', 'published_at', 'publish_time', 'created_at', 'created_utc', 'date', 'time', 'updated', 'year'):
        val = rec.get(pk)
        if val is not None and str(val).strip() != '':
            published = val
            break
    row = {'title': title[:240], 'url': url, 'snippet': snippet[:2000], 'published': published}
    if rec.get('author'):
        row['author'] = str(rec['author']).strip()
    return row


def run_opencli_search(
    site_name: str,
    entry: dict[str, Any],
    query: str,
    *,
    limit: int = 5,
    page: int = 1,
    language: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run one manifest-verified read-only `opencli <site> search` adapter."""
    from .platforms import Failure

    if site_name in _BLOCKED_OPENCLI_SITES or entry.get('access') != 'read' or _is_blocked_domain(entry.get('domain')):
        raise Failure('rejected', f'OpenCLI site {site_name!r} is blocked from automatic fallback')
    if entry.get('browser') and not allow_browser_fallback():
        raise Failure('unavailable', f'Browser-backed OpenCLI fallback disabled ({site_name})')

    base = _resolve_opencli_cmd()
    if not base:
        raise Failure('unavailable', 'opencli executable is unavailable')

    arg_names = {
        str(a.get('name') or '').strip()
        for a in (entry.get('args') or [])
        if isinstance(a, dict) and not a.get('positional')
    }
    cmd = [*base, site_name, 'search']
    if 'limit' in arg_names:
        cmd.extend(['--limit', str(max(1, min(int(limit), 50)))])
    if 'page' in arg_names and int(page) > 1:
        cmd.extend(['--page', str(int(page))])
    if language:
        if 'language' in arg_names:
            cmd.extend(['--language', str(language)])
        elif 'lang' in arg_names:
            cmd.extend(['--lang', str(language)])
    cmd.extend(['-f', 'json', '--', str(query)])

    payload = _run_local_json(cmd, engine_label=f'opencli:{site_name}')
    items = payload.get('data') if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise Failure('content_error', f'opencli:{site_name} response schema mismatch')

    rows: list[dict[str, Any]] = []
    for rec in items:
        if not isinstance(rec, dict):
            continue
        norm = _opencli_normalize_row(site_name, rec)
        if norm is not None:
            rows.append(norm)

    is_public = str(entry.get('strategy') or '').lower() == 'public' and not bool(entry.get('browser'))
    meta: dict[str, Any] = {
        'provider': 'opencli',
        'engine': f'opencli:{site_name} (local-cli fallback)',
        'opencli_site': site_name,
        'fallback_type': 'local_cli',
        'auth_mode': 'local_cli_public' if is_public else 'local_cli_authenticated',
        'already_paged': True,
    }
    if not is_public:
        meta['identity'] = 'authenticated_local_cli'
    if site_name == 'twitter':
        meta['extra_allowed_domains'] = ('x.com', 'twitter.com')
    elif site_name == 'weixin':
        meta['extra_allowed_domains'] = ('mp.weixin.qq.com', 'weixin.sogou.com')
    return rows[:int(limit)], meta


def search_local_cli(
    platform: str,
    query: str,
    *,
    site: str | None = None,
    after: str | None = None,
    before: str | None = None,
    language: str | None = None,
    limit: int = 5,
    page: int = 1,
    headless_only: bool = False,
    skip_labels: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]] | None, dict[str, Any], dict[str, dict[str, str]]]:
    """Cascade across local headless CLIs and safe read-only OpenCLI search adapters."""
    from .platforms import Failure, _has_matching_rows

    if not is_enabled():
        return None, {}, {}
    pid = str(platform or '').strip().lower()
    if pid in _BLOCKED_OPENCLI_SITES or _is_blocked_domain(site):
        return None, {}, {}

    failures: dict[str, dict[str, str]] = {}
    attempts: list[tuple[str, Any]] = []

    if pid in {'x', 'twitter'} or _norm_host(site) in {'x.com', 'twitter.com'}:
        attempts.append((
            'twitter-cli',
            lambda: run_twitter_cli(query, after=after, before=before, language=language, limit=limit, page=page),
        ))
    elif pid == 'xiaohongshu' or _norm_host(site) == 'xiaohongshu.com':
        attempts.append(('xhs-cli', lambda: run_xhs_cli(query, limit=limit, page=page)))
    elif pid in {'bilibili', 'bilibili-site', 'bilibili-wbi'} or _norm_host(site) == 'bilibili.com':
        attempts.append(('bili-cli', lambda: run_bili_cli(query, limit=limit, page=page)))

    resolved = resolve_opencli_site(pid, site=site)
    if resolved is not None:
        oc_site, oc_entry = resolved
        if not (headless_only and oc_entry.get('browser')):
            attempts.append((
                f'opencli:{oc_site}',
                lambda s=oc_site, e=oc_entry: run_opencli_search(s, e, query, limit=limit, page=page, language=language),
            ))

    for label, fn in attempts:
        if label in skip_labels:
            continue
        try:
            raw, meta = fn()
        except Failure as exc:
            if exc.state not in _RECOVERABLE_STATES:
                raise
            failures[label] = {'state': exc.state, 'reason': scrub_url_credentials(exc.reason)}
            continue
        extra_domains = tuple(meta.get('extra_allowed_domains') or ())
        has_rows = _has_matching_rows(raw, site=site, extra_domains=extra_domains) if site else _has_matching_rows(raw)
        if has_rows:
            return raw, meta, failures
        failures[label] = {'state': 'empty', 'reason': '0 matching rows'}

    return None, {}, failures
