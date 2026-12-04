"""Request field mappings and response formats for paid search providers."""

import json
from urllib.parse import urlencode
from .platform_context import Failure, public_url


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
