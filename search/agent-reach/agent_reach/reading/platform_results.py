"""Offline validation, pagination and normalization of reading and search results."""

import calendar
import contextlib
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from .platform_context import Failure, public_url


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


def failure_result(exc):
    return {'state': exc.state, 'reason': exc.reason, **exc.details}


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


def input_json(path):
    target = Path(path)
    if not target.is_file() or target.is_symlink() or target.stat().st_size > 65536:
        raise Failure('rejected', 'Expected regular JSON input at most 64 KiB')
    try:
        return json.loads(target.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError):
        raise Failure('rejected', 'Invalid JSON input') from None
