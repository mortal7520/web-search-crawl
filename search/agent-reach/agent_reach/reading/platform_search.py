"""Input, provider response, and output contracts for a single platform search."""

import contextlib
from dataclasses import dataclass
import datetime as dt
import re
import time
from urllib.parse import quote, urlencode, urlsplit

from .platform_context import Failure, public_url
from .platform_results import _date, normalize_results
from .state import MAX_TTL


@dataclass
class SearchRequest:
    platform: str
    query: str
    site: str | None
    after: str | None
    before: str | None
    language: str | None
    limit: int
    page: int
    official: bool
    headless: bool

    def validate(self, spec, cache_ttl):
        from . import search_registry

        if isinstance(cache_ttl, bool) or not isinstance(cache_ttl, int) or not 0 <= cache_ttl <= MAX_TTL:
            raise Failure('rejected', 'Invalid cache TTL')
        if spec is None or spec.tier == 'browser' or not str(self.query).strip() or len(self.query) > 2000 or not 1 <= self.limit <= 50 or not 1 <= self.page <= 100:
            raise Failure('rejected', 'Invalid search platform, query, limit (1..50), or page (1..100)',
                          available=sorted(search_registry.PROTOCOL_PLATFORMS + search_registry.SITE_PLATFORMS),
                          browser_only=sorted(search_registry.BROWSER_PLATFORMS))
        for value in (self.after, self.before):
            if value and _date(value) != value:
                raise Failure('rejected', 'Dates must use YYYY-MM-DD')
        if self.after and self.before and self.after > self.before:
            raise Failure('rejected', '--after must not follow --before')
        if self.language and not re.fullmatch(r'[A-Za-z0-9_+#.-]{1,40}', self.language):
            raise Failure('rejected', 'Language must be a language tag or GitHub programming language')
        explicit_site = bool(self.site)
        if explicit_site:
            target = self.site if '/' in self.site or ':' in self.site else 'https://' + self.site
            self.site = urlsplit(public_url(target)).hostname
        if spec.tier == 'site':
            if explicit_site and not (self.site == spec.domain or self.site.endswith('.' + spec.domain)
                                  or spec.domain.endswith('.' + self.site)):
                raise Failure('rejected', f'--site {self.site!r} contradicts platform {self.platform!r} ({spec.domain})')
            self.site = spec.domain
            self.official = self.official or True
        if self.official and not self.site:
            raise Failure('rejected', '--official requires --site; the CLI cannot infer an official domain')

    def filters(self):
        return dict(site=self.site, after=self.after, before=self.before, language=self.language, official=self.official)

    def protocol_options(self):
        return dict(after=self.after, before=self.before, language=self.language, limit=self.limit, page=self.page)

    def candidates(self, spec, provider, local_cli, *, json_read, web_search, check_cooldown):
        from . import search_registry

        builtin = spec.mode in {'exa', 'github', 'bilibili', 'crossref'}
        protocol_local = (local_cli and spec.tier == 'protocol' and self.platform not in search_registry.OPT_IN_PLATFORMS
                          and self.platform not in {'web', 'github', 'papers'})
        if spec.tier != 'site' and self.platform != 'web' and not protocol_local:
            check_cooldown(provider)
        if spec.tier == 'protocol' and (not builtin or self.platform == 'bilibili'):
            rows, detail = self._protocol_rows(spec, provider, protocol_local, json_read, check_cooldown)
        elif spec.tier == 'site' or self.platform == 'web':
            rows, detail = web_search(self.query, platform=self.platform, headless_only=self.headless,
                                      limit=self.limit, page=self.page, **self.filters())
            detail = dict(detail)
            if spec.tier == 'site':
                detail['tier_note'] = (
                    f'No public search endpoint for {self.platform}; results come from a web '
                    f'provider constrained to {spec.domain}. An empty result is reported as '
                    f'zero records, not as success.'
                )
        elif self.platform == 'github':
            rows, detail = self._github(json_read)
        else:
            rows, detail = self._crossref(json_read)
        return rows, {'provider': provider, 'date_semantics': 'inclusive publication/creation date bounds',
                      'tier': spec.tier, **detail}

    def _protocol_rows(self, spec, provider, use_local, json_read, check_cooldown):
        from . import local_cli_fallback, search_registry

        def primary():
            if spec.mode in {'exa', 'github', 'bilibili', 'crossref'}:
                return self._bilibili(json_read)
            return search_registry.fetch_protocol(self.platform, self.query, **self.protocol_options())

        if not use_local:
            return primary()
        failure = None
        try:
            check_cooldown(provider)
            rows, detail = primary()
            if rows:
                return rows, detail
        except Failure as exc:
            if exc.state not in {'cooldown', 'rate_limited', 'unavailable', 'network_error', 'blocked', 'timeout', 'content_error'}:
                raise
            failure = exc
            rows, detail = [], {}
        cli_rows, cli_meta, cli_failures = local_cli_fallback.search_local_cli(
            self.platform, self.query, site=self.site, headless_only=self.headless, **self.protocol_options())
        if cli_rows is None:
            if failure is not None:
                raise failure
            return rows, detail
        status = {'state': failure.state, 'reason': failure.reason} if failure else {'state': 'empty', 'reason': '0 matching rows'}
        return cli_rows, {**detail, **cli_meta, 'engine_failures': {self.platform: status, **cli_failures},
                          'primary_engine_failure': {'engine': self.platform, **status}}

    def _bilibili(self, json_read):
        response = json_read('https://api.bilibili.com/x/web-interface/search/all/v2?' + urlencode({'keyword': self.query, 'page': self.page, 'pagesize': self.limit}))
        data = response['data']
        groups = data.get('data', {}).get('result') if isinstance(data, dict) and isinstance(data.get('data'), dict) else None
        if not isinstance(groups, list):
            raise Failure('content_error', 'Bilibili result schema mismatch')
        items = [row for group in groups if isinstance(group, dict) and group.get('result_type') == 'video' for row in group.get('data', [])]
        return items, {'url': response['url'], 'filter_note': 'Publication dates are filtered locally; missing language metadata is excluded when --language is set.'}

    def _github(self, json_read):
        text = self.query
        if self.after:
            text += ' created:>=' + self.after
        if self.before:
            text += ' created:<=' + self.before
        if self.language:
            text += ' language:' + self.language
        response = json_read('https://api.github.com/search/repositories?' + urlencode({'q': text, 'per_page': self.limit, 'page': self.page}))
        data = response['data']
        if not isinstance(data, dict) or not isinstance(data.get('items'), list):
            raise Failure('content_error', 'GitHub result schema mismatch')
        raw = data['items']
        return raw, dict(url=response['url'], total_results=data.get('total_count'), incomplete_results=data.get('incomplete_results'), language_semantics='primary repository programming language')

    def _crossref(self, json_read):
        params = {'query': self.query, 'rows': self.limit, 'offset': (self.page - 1) * self.limit}
        filters = [key + ':' + value for key, value in [('from-pub-date', self.after), ('until-pub-date', self.before)] if value]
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
        return raw, dict(url=response['url'], total_results=message.get('total-results'),
                    date_semantics='Inclusive bounds; the entire possible publication interval must satisfy requested dates',
                    filter_note='Crossref year/month/day precision is preserved. Interval bounds are uncertainty, not an exact publication date; missing or overlapping dates do not pass filters. DOI landing links are not full-text retrieval.')

    def response(self, raw, meta, cache_ttl, now):
        filter_diagnostics = {}
        already_paged = bool(meta.pop('already_paged', False))
        extra_domains = tuple(meta.pop('extra_allowed_domains', ()) or ())
        auth_identity = meta.pop('identity', None)
        norm_limit = self.limit if (already_paged or self.platform != 'web') else self.limit * self.page
        rows = normalize_results(raw, self.platform, site=self.site, after=self.after, before=self.before,
                                 language=self.language, official=self.official, limit=norm_limit,
                                 diagnostics=filter_diagnostics, extra_domains=extra_domains)
        if self.platform == 'web' and not already_paged:
            rows = rows[(self.page - 1) * self.limit:self.page * self.limit]
        result = {'state': 'read_ok', 'platform': self.platform, 'data': rows, 'page': self.page, 'limit': self.limit,
                  'returned': len(rows), 'filters': self.filters(),
                  'source': meta, 'filter_diagnostics': {**filter_diagnostics, 'page_returned': len(rows)},
                  'fetched_at': now(), 'cache_hit': False,
                  'expires_at': (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=cache_ttl)).isoformat() if cache_ttl else None,
                  'note': 'Search records are unverified evidence. Local filters can reduce a provider page; missing metadata does not pass a requested filter.'}
        if auth_identity:
            result['identity'] = auth_identity
        for name in ('url', 'incomplete_results'):
            if name in meta:
                result[name] = meta[name]
        return result


def record_outcome(platform, provider, result, started, cache_hit):
    with contextlib.suppress(Exception):
        from . import router

        rows = result.get('data') or []
        router.BanditRouter().record_outcome(
            platform=platform, engine=str(result.get('source', {}).get('engine') or provider),
            usable=bool(rows), total_ms=(time.monotonic() - started) * 1000.0,
            returned=len(rows), cache_hit=cache_hit,
        )
