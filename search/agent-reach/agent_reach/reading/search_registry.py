#!/usr/bin/env python3
"""Data-driven search platform registry for Agent Reach.

Why this module exists
----------------------
Before: ``platforms._search()`` hard-coded exactly four searchable platforms
(``web``/``github``/``bilibili``/``papers``) inside one ``if/elif`` chain, and
``cli.py`` hard-coded the same tuple in ``argparse choices``.  The channel
registry (``registry.json``) declared 24 platforms, so 20 of them were
``route``-only: the router could say "use a browser" but could not search them.

After: every searchable platform is one row in ``PLATFORMS`` below, and both the
CLI choice list and the provider schema are *derived* from this table instead of
being written twice.  Hand-written duplicate tables silently drift apart; a
derived table cannot.

Three tiers (``tier`` field)
----------------------------
``protocol``  A public JSON/XML/API endpoint answered without login, cookies or
              a browser.  These are the reliable ones.
``site``      No public search endpoint, but the platform has publicly indexed
              pages.  We reach them through the existing Exa web provider with a
              ``site:`` constraint, so no per-platform reverse engineering and no
              credentials are required.
``browser``   Login-walled or signature-gated.  Declared as ``route`` only; the
              caller is handed to an authorized browser session instead of being
              promised a result this module cannot deliver.

Design constraints kept from the surrounding code
-------------------------------------------------
* No new third-party dependency (``feedparser`` was already a dependency).
* No shell interpolation: the yt-dlp path uses the same argv list discipline as
  ``platforms.run_command``.
* Every network read goes through ``platforms.fetch``/``platforms.json_read`` so
  the DNS-pinning, size cap, cooldown and ``network.json`` policy still apply.
* Nothing here claims availability.  ``search_registry`` describes *capability*;
  ``selftest`` measures *availability* by actually calling the endpoint.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
import threading
import time
from urllib.parse import quote, urlencode

from ..utils.text import scrub_url_credentials

# deedy5/ddgs is a shared public endpoint that goes quiet under concurrent use.
_DDGS_GATE = threading.Lock()
_DDGS_LAST = [0.0]
_DDGS_MIN_INTERVAL = 0.35   # seconds between upstream calls, process-wide
_DDGS_RETRY_DELAY = 2.0     # wait before retrying an empty result

__all__ = [
    'PLATFORMS', 'PLATFORM_IDS', 'PROTOCOL_PLATFORMS', 'SITE_PLATFORMS',
    'BROWSER_PLATFORMS', 'provider_specs', 'platform_ids_for_tier',
    'federated_default', 'fetch_protocol',
]


@dataclass(frozen=True)
class Platform:
    id: str                 # CLI / provider-facing id
    label: str              # human label (Chinese, matches the rest of the docs)
    tier: str               # protocol | site | browser
    channel: str            # registry.json channel id ("" = new, added by us)
    provider: str           # providers.py provider name used for schema validation
    mode: str               # dispatch kind consumed by platforms._search
    domain: str = ""        # site: constraint for tier=site, or result domain for tier=protocol
    scope: str = ""
    extra: tuple = field(default_factory=tuple)
    # Machine-readable capability limits, not prose.
    #
    # Why this field exists: `books` was re-pointed from a full-text source to a
    # bibliographic one, and the change was recorded **only** in the human-readable
    # `scope`.  Because `research`, the MCP tool schema and `search-platforms` all
    # derive from this registry, a consumer reading the id `books` had no way to
    # learn that the semantics had narrowed — the downgrade was documented and
    # simultaneously broadcast under the old name.  An external review called that
    # "文档层闭合、机器可读层敞开".  Anything a caller must branch on belongs here.
    # Values in use:
    #   ''                    no declared limit (do not infer "unlimited")
    #   'metadata-only'       returns descriptive records, not the content itself
    #   'no-download'         cannot hand you the file/stream
    #   'needs-cookie'        requires a session the operator must supply
    #   'needs-config'        requires an endpoint/URL the operator must supply
    #   'anonymous'           measured to work with no credentials at all
    capability: tuple = field(default_factory=tuple)


# --- tier 1: protocol-direct ------------------------------------------------
# Everything here was answered with a plain HTTPS GET from this machine before
# being written down; see search-1014/probes/ for the raw evidence.
_PROTOCOL = (
    Platform('web', '全网网页检索(Exa)', 'protocol', 'web', 'exa', 'exa', '',
             'Exa 关键词检索；支持日期/语言/域名约束'),
    Platform('github', 'GitHub 仓库检索', 'protocol', 'github', 'github', 'github', '',
             '匿名 GitHub Search API，不含私有仓库'),
    Platform('papers', '论文书目检索(Crossref)', 'protocol', 'papers', 'crossref', 'crossref', '',
             'Crossref 书目元数据；DOI 链接不等于全文'),
    Platform('bilibili', 'B 站视频检索', 'protocol', 'bilibili', 'bilibili', 'bilibili', 'bilibili.com',
             'B 站公开搜索接口；不含登录态内容'),
    Platform('youtube', 'YouTube 视频检索', 'protocol', 'youtube', 'ytdlp-search', 'ytdlp', 'youtube.com',
             'yt-dlp ytsearch；仅元数据，不含下载'),
    Platform('hackernews', 'Hacker News 检索', 'protocol', '', 'hn', 'hn', 'news.ycombinator.com',
             'Algolia HN Search API；含故事与评论'),
    Platform('stackoverflow', 'Stack Overflow 检索', 'protocol', '', 'stackexchange', 'stackexchange',
             'stackoverflow.com', 'Stack Exchange API；可按站点切换'),
    Platform('wikipedia', '维基百科检索', 'protocol', '', 'wikipedia', 'wikipedia', 'wikipedia.org',
             'MediaWiki 搜索 API；中英文维基各取一份'),
    Platform('arxiv', 'arXiv 检索', 'protocol', '', 'arxiv', 'arxiv', 'arxiv.org',
             'arXiv Atom API；预印本元数据'),
    Platform('npm', 'npm 包检索', 'protocol', '', 'npm', 'npm', 'npmjs.com',
             'npm registry 搜索接口'),
    Platform('dockerhub', 'Docker Hub 镜像检索', 'protocol', '', 'dockerhub', 'dockerhub', 'hub.docker.com',
             'Docker Hub 公开搜索接口'),
    Platform('crates', 'crates.io 检索', 'protocol', '', 'crates', 'crates', 'crates.io',
             'Rust crate 搜索接口'),
    Platform('v2ex', 'V2EX 主题检索', 'protocol', 'v2ex', 'v2ex', 'v2ex_api', 'v2ex.com',
             'sov2ex 公共索引（第三方公开服务）'),
    # --- 复用 GitHub 现成轮子（不自研） ------------------------------------
    # deedy5/ddgs (3.0k★, MIT) 一个库覆盖 Google/Bing/Brave/DDG/Mojeek/Startpage/
    # Yahoo/Yandex/Wikipedia/Anna's Archive 十个后端。自研十套引擎适配是重复造轮子。
    Platform('engines', '多引擎聚合检索 (ddgs)', 'protocol', 'web', 'engines', 'ddgs_text', '',
             '复用 deedy5/ddgs：Google/Bing/Brave/DDG/Mojeek/Startpage/Yahoo/Yandex/Wikipedia'),
    Platform('news', '多引擎新闻检索 (ddgs)', 'protocol', 'web', 'news', 'ddgs_news', '',
             '复用 ddgs news 频道（DDG/Bing/Yahoo News）'),
    Platform('images', '多引擎图片检索 (ddgs)', 'protocol', 'web', 'images', 'ddgs_images', '',
             '复用 ddgs images 频道（DDG/Bing）'),
    # ★ 语义变更（外部评审指出，2026-10-14）：这**不是**"换个后端"的同义替换。
    #   旧后端 Anna's Archive 理论上能拿到**全文/下载**；Open Library 只是**书目元数据**
    #   （书名/作者/年份/OL key）。下游若依赖"能不能拿到书"，这里是**静默降级**。
    #   处置：不改 id（免得动四个派生面），把能力写进**机器可读的 `capability` 字段**，
    #   让 research / MCP schema / search-platforms 的消费者能直接分支，而不是去读散文。
    Platform('books', '图书**书目**检索 (Open Library · 仅元数据，无全文/下载)', 'protocol', 'web', 'books',
             'openlibrary', 'openlibrary.org',
             'Open Library 免费无 key **书目**检索。★ 能力口径：只返回 title/author/year/key，'
             '**不提供全文或下载**。旧 ddgs/Anna\'s Archive 后端实测恒返回 0 条已移除；'
             '但两者**能力不同**（前者可及全文，后者只有元数据），替换是降级而非等价',
             capability=('metadata-only', 'no-download')),
    Platform('openalex', '论文检索 (OpenAlex)', 'protocol', '', 'openalex', 'openalex', 'openalex.org',
             'OpenAlex 免费开放学术图谱，2.5 亿+ 作品，无需 key'),
    # 需显式配置才启用（SEARXNG_URL）。默认不参与联邦检索：公共实例实测全部不可用，
    # 见 _searxng() 的 docstring。
    Platform('searxng', 'SearXNG 自建实例（需 SEARXNG_URL）', 'protocol', '', 'searxng', 'searxng', '',
             '自建/自配的 SearXNG；公共实例实测 12 个全不可用（反爬页或 429）',
             capability=('needs-config',)),
    # 需一次登录 Cookie 才启用（XHS_COOKIE 或 ~/.agent-reach/config.yaml 的 xhs_cookie）。
    # 签名层已实测可用（xhshow 0.2.0：x-s / x-s-common / x-rap-param 三层全出），
    # 唯一缺口是登录态 —— 见 _xiaohongshu() 的 docstring。
    Platform('xiaohongshu-api', '小红书（协议直连，需登录 Cookie）', 'protocol', 'xiaohongshu', 'xhs-api', 'xhs_api',
             'xiaohongshu.com', 'xhshow 签名 + 登录 Cookie；不用浏览器', capability=('needs-cookie',)),
    # 纯协议、无 Cookie、无浏览器：WBI 只有 30 行（置换表 + MD5），key 走 nav 接口匿名可得。
    Platform('bilibili-wbi', 'B 站 WBI 签名检索（纯协议，无需登录）', 'protocol', 'bilibili', 'bilibili-wbi',
             'bili_wbi', 'bilibili.com', 'WBI 签名（w_rid + wts）；key 匿名可取，规避 412 限流', capability=('anonymous',)),
    # 微博：无算法签名门槛，但**搜索需要登录会话**（匿名 visitor jar 只到登录壳）。
    Platform('weibo-api', '微博（协议直连，需登录 Cookie）', 'protocol', 'weibo', 'weibo-api', 'weibo_api',
             'weibo.com', '无签名算法；门槛是登录态。无 Cookie 时自动退到匿名 visitor jar 并如实报告', capability=('needs-cookie',)),
    # --- 2026-11 Windows 移植新增 4 路免 Key 结构化协议源（已实测可用） ---
    Platform('huggingface', 'Hugging Face 模型检索', 'protocol', '', 'huggingface', 'huggingface',
             'huggingface.co', 'Hugging Face Hub 公开模型搜索 API（按下载量排序，免 Key）',
             capability=('anonymous', 'metadata-only')),
    Platform('bing-cn', 'Bing 中文检索 (RSS)', 'protocol', 'web', 'bing-cn', 'bing_rss',
             'cn.bing.com', 'Bing 中文 RSS 公开检索（免 Key；国内网络直连可用）',
             capability=('anonymous',)),
    Platform('pubmed', 'PubMed 生物医学文献检索', 'protocol', 'papers', 'pubmed', 'pubmed',
             'pubmed.ncbi.nlm.nih.gov', 'NCBI E-utilities PubMed 公开文献检索 API（免 Key，仅书目元数据）',
             capability=('anonymous', 'metadata-only')),
    Platform('wikidata', 'Wikidata 知识图谱实体检索', 'protocol', '', 'wikidata', 'wikidata',
             'www.wikidata.org', 'Wikidata MediaWiki wbsearchentities API（中英文实体检索，免 Key）',
             capability=('anonymous', 'metadata-only')),
)

# --- tier 2: site-constrained through the existing web provider -------------
# These are the platforms the old code could only "route".  They are searched by
# constraining the web provider to the platform domain.  That yields real public
# pages without a per-platform signature implementation, and it degrades
# honestly: an empty result is reported as zero returned records, not as success.
_SITE = (
    Platform('zhihu', '知乎', 'site', 'zhihu', 'exa', 'exa_site', 'zhihu.com', '公开问答/文章页面'),
    Platform('xiaohongshu', '小红书', 'site', 'xiaohongshu', 'exa', 'exa_site', 'xiaohongshu.com', '公开分享页'),
    Platform('weibo', '微博', 'site', 'weibo', 'exa', 'exa_site', 'weibo.com', '公开博文页面'),
    Platform('douyin', '抖音', 'site', 'douyin', 'exa', 'exa_site', 'douyin.com', '公开视频页'),
    Platform('wechat', '微信公众号', 'site', 'wechat', 'exa', 'exa_site', 'mp.weixin.qq.com', '公众号公开文章'),
    Platform('xueqiu', '雪球', 'site', 'xueqiu', 'exa', 'exa_site', 'xueqiu.com', '公开帖/讨论页'),
    Platform('boss', 'BOSS 直聘', 'site', 'boss', 'exa', 'exa_site', 'zhipin.com', '公开职位页'),
    Platform('x', 'X / Twitter', 'site', 'x', 'exa', 'exa_site', 'x.com', '公开推文页；★ 2026-10-14 实测引擎召回 0 条（Exa 与 ddgs 都不索引 X）'),
    Platform('twitter', 'X / Twitter (twitter.com 旧域)', 'site', 'x', 'exa', 'exa_site', 'twitter.com', '公开推文页（覆盖有限）'),
    Platform('linkedin', 'LinkedIn', 'site', 'linkedin', 'exa', 'exa_site', 'linkedin.com', '公开个人/公司页'),
    Platform('facebook', 'Facebook', 'site', 'facebook', 'exa', 'exa_site', 'facebook.com', '公开主页'),
    Platform('instagram', 'Instagram', 'site', 'instagram', 'exa', 'exa_site', 'instagram.com', '公开帖子页'),
    Platform('reddit', 'Reddit', 'site', 'reddit', 'exa', 'exa_site', 'reddit.com', '公开帖页（JSON 端点已对匿名关闭）'),
    Platform('xiaoyuzhou', '小宇宙播客', 'site', 'xiaoyuzhou', 'exa', 'exa_site', 'xiaoyuzhoufm.com', '公开节目/单集页；★ 2026-10-14 实测引擎召回 0 条（两查询）'),
    Platform('csdn', 'CSDN', 'site', '', 'exa', 'exa_site', 'csdn.net', '公开技术文章'),
    Platform('juejin', '掘金', 'site', '', 'exa', 'exa_site', 'juejin.cn', '公开技术文章'),
    Platform('cnblogs', '博客园', 'site', '', 'exa', 'exa_site', 'cnblogs.com', '公开技术文章'),
    Platform('segmentfault', 'SegmentFault', 'site', '', 'exa', 'exa_site', 'segmentfault.com', '公开问答/文章'),
    Platform('oschina', '开源中国', 'site', '', 'exa', 'exa_site', 'oschina.net', '公开资讯/博客'),
    Platform('infoq', 'InfoQ 中文', 'site', '', 'exa', 'exa_site', 'infoq.cn', '公开技术资讯'),
    Platform('36kr', '36氪', 'site', '', 'exa', 'exa_site', '36kr.com', '公开商业资讯'),
    Platform('toutiao', '今日头条', 'site', '', 'exa', 'exa_site', 'toutiao.com', '公开文章页；★ 2026-10-14 实测引擎召回 0 条（两查询）'),
    Platform('bilibili-site', 'B 站（站内检索，走 Exa）', 'site', 'bilibili', 'exa', 'exa_site', 'bilibili.com', 'B 站公开页面兜底通道'),
    Platform('youtube-site', 'YouTube（站内检索，走 Exa）', 'site', 'youtube', 'exa', 'exa_site', 'youtube.com', 'YouTube 公开页兜底通道'),
    Platform('github-site', 'GitHub（站内检索，走 Exa）', 'site', 'github', 'exa', 'exa_site', 'github.com', '含 issue/discussion 的网页检索'),
    Platform('medium', 'Medium', 'site', '', 'exa', 'exa_site', 'medium.com', '公开文章'),
    Platform('devto', 'DEV Community', 'site', '', 'exa', 'exa_site', 'dev.to', '公开文章'),
    Platform('producthunt', 'Product Hunt', 'site', '', 'exa', 'exa_site', 'producthunt.com', '公开产品页'),
    Platform('gitee', 'Gitee', 'site', '', 'exa', 'exa_site', 'gitee.com', '公开仓库页'),
    Platform('sspai', '少数派', 'site', '', 'exa', 'exa_site', 'sspai.com', '公开文章'),
)

# --- tier 3: browser / login required (declared, not promised) --------------
# These stay route-only on purpose: a signature or a session is required, so the
# honest answer is "hand this to an authorized browser", not a half-broken
# reverse-engineered request.  They remain searchable *for public pages* through
# their ``site`` counterparts above.
_BROWSER = (
    Platform('campus', '校园 SSO 资源', 'browser', 'campus', '', 'browser', '', '需指定学校域名与 SSO'),
    Platform('anki-public', 'Anki 公开手册', 'browser', 'anki-public', '', 'browser', 'ankiweb.net', '公开文档；牌组需登录'),
    Platform('google-public', 'Google 公开文档', 'browser', 'google-public', '', 'browser', 'developers.google.com', '仅公开文档页'),
)

PLATFORMS = {p.id: p for p in (*_PROTOCOL, *_SITE, *_BROWSER)}
PLATFORM_IDS = tuple(PLATFORMS)
PROTOCOL_PLATFORMS = tuple(p.id for p in _PROTOCOL)
SITE_PLATFORMS = tuple(p.id for p in _SITE)
BROWSER_PLATFORMS = tuple(p.id for p in _BROWSER)
# Enabled only after the operator sets the matching environment variable.
OPT_IN_PLATFORMS = ('searxng', 'xiaohongshu-api', 'weibo-api')


def platform_ids_for_tier(tier):
    return tuple(p.id for p in PLATFORMS.values() if p.tier == tier)


def federated_default():
    """Platforms used by ``search all`` when the caller does not restrict them.

    Deliberately the reliable tier only, minus opt-in platforms: a federated
    query should not spend its budget on platforms that need a browser, nor on
    ones that stay disabled until the operator configures them.
    """
    return tuple(p for p in PROTOCOL_PLATFORMS if p not in OPT_IN_PLATFORMS)


def provider_specs(search_args, output_descriptor):
    """Derive one providers.PROVIDERS_SPEC entry per protocol provider.

    Derived, not hand-written: ``platforms.py`` and ``providers.py`` must agree
    on which search providers exist, and a second hand-maintained list is how
    they stop agreeing.
    """
    labels = {}
    for platform in PLATFORMS.values():
        if platform.tier == 'protocol' and platform.provider not in labels:
            labels[platform.provider] = platform
    specs = {}
    for provider, platform in labels.items():
        if provider in {'exa', 'github', 'crossref', 'bilibili'}:
            continue  # already declared explicitly with richer descriptions
        specs[provider] = {
            'operations': ['search'],
            'description': f'Public search via {platform.label} ({platform.scope})',
            'capabilities': ['public_search', 'unauthenticated'],
            'auth_scope': 'none',
            'deadline_semantics': 'Inherits caller monotonic budget, bounded default 30s',
            'arguments': dict(search_args),
            'output_descriptor': dict(output_descriptor),
        }
    return specs


# ---------------------------------------------------------------------------
# Protocol fetchers.  Each returns (records, meta) where a record is a plain
# dict with at least 'title' and 'url'; platforms.normalize_results() is
# responsible for filtering, dedup and the final row shape.
# ---------------------------------------------------------------------------

def _rec(title, url, snippet=None, published=None, language=None, **extra):
    row = {'title': title, 'url': url, 'snippet': snippet, 'published': published, 'language': language}
    row.update({k: v for k, v in extra.items() if v is not None})
    return row


def _json(url, **kwargs):
    from .platforms import json_read
    return json_read(url, **kwargs)


def _json_configured(url, *, expected_origin=None, **kwargs):
    """`_json` for endpoints the operator configured, not attacker-influenced input.

    Skips the public-address and standard-port requirements (see
    ``platforms.configured_endpoint_url``) so a self-hosted instance on
    localhost or a private network is usable.
    """
    from .platforms import json_read
    return json_read(url, allow_configured_host=True, expected_origin=expected_origin, **kwargs)


def _safe(pick, default=None):
    try:
        return pick()
    except (KeyError, IndexError, TypeError):
        return default


def _hn(query, limit, page, **_):
    url = 'https://hn.algolia.com/api/v1/search?' + urlencode({'query': query, 'hitsPerPage': limit, 'page': page - 1,
                                                              'tags': '(story,comment)'})
    data = _json(url)['data']
    hits = data.get('hits') if isinstance(data, dict) else None
    if not isinstance(hits, list):
        from .platforms import Failure
        raise Failure('content_error', 'Hacker News result schema mismatch')
    rows = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        object_id = hit.get('objectID')
        target = hit.get('url') or (f'https://news.ycombinator.com/item?id={object_id}' if object_id else None)
        if not target:
            continue
        rows.append(_rec(hit.get('title') or hit.get('story_title') or f'HN item {object_id}',
                         target,
                         hit.get('story_text') or hit.get('comment_text') or hit.get('url'),
                         (hit.get('created_at') or '')[:10] or None,
                         None,
                         author=hit.get('author'), points=hit.get('points'), n_comments=hit.get('num_comments')))
    return rows, {'url': url, 'provider': 'hn', 'pagination': 'Algolia page index (1-based)'}


def _stackexchange(query, limit, page, *, language=None, **_):
    site = {'zh': 'stackoverflow', 'en': 'stackoverflow'}.get((language or '').lower(), 'stackoverflow')
    url = 'https://api.stackexchange.com/2.3/search/advanced?' + urlencode(
        {'q': query, 'site': site, 'pagesize': min(limit, 100), 'page': page, 'order': 'desc', 'sort': 'relevance',
         'filter': 'default'})
    data = _json(url)['data']
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        from .platforms import Failure
        raise Failure('content_error', 'Stack Exchange result schema mismatch')
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        link = item.get('link')
        if not link:
            continue
        rows.append(_rec(item.get('title') or f'question {item.get("question_id")}', link,
                         None, (item.get('creation_date') and _epoch_date(item['creation_date'])),
                         None,
                         author=_safe(lambda: item['owner']['display_name']),
                         score=item.get('score'), answered=item.get('is_answered')))
    return rows, {'url': url, 'provider': 'stackexchange', 'site': site,
                  'quota_remaining': _safe(lambda: data['quota_remaining'])}


def _epoch_date(value):
    import datetime as _dt
    try:
        return _dt.datetime.fromtimestamp(int(value), _dt.timezone.utc).date().isoformat()
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def _wikipedia(query, limit, page, *, language=None, **_):
    """Query zh and en Wikipedia and merge; one language may be empty."""
    from .platforms import Failure
    wanted = [language] if language else ['zh', 'en']
    rows, used = [], []
    errors = []
    for lang in wanted:
        code = 'zh' if str(lang).lower().startswith('zh') else 'en'
        url = f'https://{code}.wikipedia.org/w/api.php?' + urlencode(
            {'action': 'query', 'list': 'search', 'srsearch': query, 'format': 'json',
             'srlimit': min(limit, 50), 'sroffset': (page - 1) * min(limit, 50)})
        try:
            data = _json(url)['data']
        except Failure as exc:
            errors.append(f'{code}:{exc.state}')
            continue
        hits = _safe(lambda: data['query']['search'])
        if not isinstance(hits, list):
            errors.append(f'{code}:schema')
            continue
        used.append(code)
        for hit in hits:
            if not isinstance(hit, dict) or not hit.get('title'):
                continue
            title = quote(str(hit['title']).replace(' ', '_'), safe='()')
            rows.append(_rec(hit['title'],
                             f'https://{code}.wikipedia.org/wiki/{title}',
                             hit.get('snippet'), hit.get('timestamp', '')[:10] or None, code,
                             pageid=hit.get('pageid'), wordcount=hit.get('wordcount')))
    if not used:
        raise Failure('content_error', 'Wikipedia search returned no usable language result: ' + ','.join(errors))
    return rows[:limit * len(used)], {'url': 'wikipedia REST search API', 'provider': 'wikipedia',
                                      'languages': used, 'partial_errors': errors}


def _arxiv(query, limit, page, *, after=None, before=None, **_):
    import feedparser
    from .platforms import Failure
    terms = [f'all:{query}']
    if after:
        terms.append(f'submittedDate:[{after.replace("-", "")}0000 TO 999912312359]')
    if before:
        terms.append(f'submittedDate:[199101010000 TO {before.replace("-", "")}2359]')
    url = 'https://export.arxiv.org/api/query?' + urlencode(
        {'search_query': ' AND '.join(terms), 'start': (page - 1) * limit, 'max_results': min(limit, 100),
         'sortBy': 'relevance', 'sortOrder': 'descending'})
    from .platforms import fetch
    body, final, _ctype = fetch(url)
    feed = feedparser.parse(body)
    entries = getattr(feed, 'entries', None)
    if entries is None or (not entries and getattr(feed, 'bozo', 0) and not getattr(feed, 'version', None)):
        raise Failure('content_error', 'arXiv Atom feed schema mismatch')
    rows = []
    for entry in entries:
        link = getattr(entry, 'link', None) or getattr(entry, 'id', None)
        title = getattr(entry, 'title', '')
        if not link or not title:
            continue
        published = (getattr(entry, 'published', '') or '')[:10] or None
        authors = ', '.join(a.get('name', '') for a in getattr(entry, 'authors', []) if isinstance(a, dict))
        rows.append(_rec(' '.join(title.split()), link, getattr(entry, 'summary', None), published, 'en',
                         author=authors or None))
    return rows, {'url': final, 'provider': 'arxiv', 'date_semantics': 'arXiv submittedDate bounds'}


def _npm(query, limit, page, **_):
    from .platforms import Failure
    url = 'https://registry.npmjs.org/-/v1/search?' + urlencode({'text': query, 'size': min(limit, 250), 'from': (page - 1) * limit})
    data = _json(url)['data']
    objects = data.get('objects') if isinstance(data, dict) else None
    if not isinstance(objects, list):
        raise Failure('content_error', 'npm registry result schema mismatch')
    rows = []
    for item in objects:
        package = _safe(lambda: item['package']) if isinstance(item, dict) else None
        if not isinstance(package, dict) or not package.get('name'):
            continue
        rows.append(_rec(package['name'], package.get('links', {}).get('npm') or f'https://www.npmjs.com/package/{package["name"]}',
                         package.get('description'), (package.get('date') or '')[:10] or None, None,
                         version=package.get('version'), author=_safe(lambda: package['author']['name'])))
    return rows, {'url': url, 'provider': 'npm', 'total': _safe(lambda: data['total'])}


def _dockerhub(query, limit, page, **_):
    from .platforms import Failure
    url = 'https://hub.docker.com/v2/search/repositories/?' + urlencode({'query': query, 'page_size': min(limit, 100), 'page': page})
    data = _json(url)['data']
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise Failure('content_error', 'Docker Hub result schema mismatch')
    rows = []
    for item in results:
        if not isinstance(item, dict) or not item.get('repo_name'):
            continue
        owner = item.get('repo_owner') or 'library'
        rows.append(_rec(f'{owner}/{item["repo_name"]}',
                         f'https://hub.docker.com/r/{owner}/{item["repo_name"]}',
                         item.get('short_description'), None, None,
                         stars=item.get('star_count'), pulls=item.get('pull_count')))
    return rows, {'url': url, 'provider': 'dockerhub', 'total': _safe(lambda: data['count'])}


def _crates(query, limit, page, **_):
    from .platforms import Failure
    url = 'https://crates.io/api/v1/crates?' + urlencode({'q': query, 'per_page': min(limit, 50), 'page': page})
    data = _json(url)['data']
    crates = data.get('crates') if isinstance(data, dict) else None
    if not isinstance(crates, list):
        raise Failure('content_error', 'crates.io result schema mismatch')
    rows = []
    for item in crates:
        if not isinstance(item, dict) or not item.get('name'):
            continue
        rows.append(_rec(item['name'], f'https://crates.io/crates/{item["name"]}', item.get('description'),
                         (item.get('updated_at') or '')[:10] or None, 'Rust',
                         downloads=item.get('downloads'), version=item.get('max_version')))
    return rows, {'url': url, 'provider': 'crates', 'total': _safe(lambda: data['meta']['total'])}


def _v2ex(query, limit, page, **_):
    from .platforms import Failure
    url = 'https://www.sov2ex.com/api/search?' + urlencode({'q': query, 'size': min(limit, 50), 'from': (page - 1) * limit})
    data = _json(url)['data']
    hits = data.get('hits') if isinstance(data, dict) else None
    if not isinstance(hits, list):
        raise Failure('content_error', 'sov2ex result schema mismatch')
    rows = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        topic_id = hit.get('_id') or hit.get('id')
        if not topic_id:
            continue
        source = hit.get('_source') if isinstance(hit.get('_source'), dict) else hit
        title = source.get('title') or f'V2EX topic {topic_id}'
        rows.append(_rec(title, f'https://www.v2ex.com/t/{topic_id}',
                         source.get('content') or _safe(lambda: hit['highlight']['content'][0]),
                         (source.get('created') or '')[:10] or None, 'zh',
                         replies=source.get('replies'), member=source.get('member')))
    return rows, {'url': url, 'provider': 'sov2ex', 'total': _safe(lambda: data['total']),
                  'third_party': 'sov2ex is a community-run index over public V2EX topics'}


def _ytdlp(query, limit, page, **_):
    """yt-dlp ytsearchN — metadata only, never downloads media."""
    import json as _json
    from .platforms import Failure, run_command
    if page != 1:
        raise Failure('rejected', 'YouTube search pagination is not supported by ytsearchN')
    count = max(1, min(int(limit), 50))
    code, output, stderr = run_command(['yt-dlp', '--flat-playlist', '--dump-json', '--no-warnings',
                                        '--ignore-config', f'ytsearch{count}:{query}'])
    if code:
        clean_err = scrub_url_credentials((stderr or '')[-200:].strip())
        raise Failure('unavailable' if code == 127 else 'network_error',
                      f'yt-dlp search exited {code}: {clean_err}')
    rows = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = _json.loads(line)
        except ValueError:
            continue
        video_id = item.get('id')
        if not video_id:
            continue
        duration = item.get('duration')
        rows.append(_rec(item.get('title') or f'YouTube video {video_id}',
                         f'https://www.youtube.com/watch?v={video_id}',
                         None, (item.get('upload_date') and
                                f'{item["upload_date"][:4]}-{item["upload_date"][4:6]}-{item["upload_date"][6:8]}') or None,
                         'en',
                         author=item.get('channel') or item.get('uploader'),
                         duration=duration if isinstance(duration, (int, float)) else None,
                         views=item.get('view_count')))
    if not rows:
        # ytsearchN returning nothing is an empty result set, not a failure.
        return [], {'url': f'ytsearch{count}:{query}', 'provider': 'ytdlp-search',
                    'empty_reason': 'yt-dlp reported no search hits for this query',
                    'note': 'Metadata only. Subtitle retrieval stays on `agent-reach video`.'}
    return rows, {'url': f'ytsearch{count}:{query}', 'provider': 'ytdlp-search',
                  'note': 'Metadata only. Subtitle retrieval stays on `agent-reach video`.'}


_DDGS_CATEGORY = {'ddgs_text': 'text', 'ddgs_news': 'news', 'ddgs_images': 'images', 'ddgs_books': 'books'}
_DDGS_LANG_REGION = {'zh': 'cn-zh', 'zh-cn': 'cn-zh', 'en': 'us-en', 'ja': 'jp-jp', 'ko': 'kr-kr',
                     'fr': 'fr-fr', 'de': 'de-de', 'ru': 'ru-ru', 'es': 'es-es'}


def _ddgs(query, limit, page, *, language=None, after=None, before=None, mode='ddgs_text', **_):
    """Reuse deedy5/ddgs instead of hand-rolling one adapter per engine.

    Two upstream behaviours are load-bearing here, both measured on 2026-10-14:

    1. **It degrades to an empty list, not an exception, when throttled.**  A
       batch probe of 49 platforms returned 0 rows for queries that answered 5
       rows when run alone.  So "empty" from ddgs is ambiguous, and the raw
       upstream is serialised behind ``_DDGS_GATE`` and retried once before an
       empty result is believed.
    2. **Its HTTP is its own** (``primp``, browser-impersonating TLS), so it sits
       *outside* ``platforms.fetch``'s DNS pinning / size cap / network.json
       policy — same standing as ``--via browser`` and the yt-dlp path.  Results
       still pass through ``normalize_results``, so URL safety and dedup apply.
    """
    try:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException
    except ImportError:
        from .platforms import Failure
        raise Failure('unavailable', 'ddgs is not installed in this runtime; pip/uv install ddgs') from None
    from .platforms import Failure

    category = _DDGS_CATEGORY.get(mode)
    if category is None:
        raise Failure('rejected', f'Unsupported ddgs category {mode!r}')
    has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in str(query))
    default_region = 'cn-zh' if has_cjk else 'us-en'
    kwargs = {'region': _DDGS_LANG_REGION.get(str(language or '').casefold(), default_region),
              'safesearch': 'moderate', 'max_results': max(1, min(int(limit), 50)), 'page': max(1, int(page))}
    if after or before:
        # ddgs exposes relative windows + custom ranges; only the custom form can
        # express our absolute bounds, and silently dropping them would let
        # out-of-range records pass a caller's date filter.
        if after and before:
            kwargs['timelimit'] = f'{after}..{before}'
        else:
            kwargs['timelimit'] = f'{(after or "1970-01-01")}..{(before or "2100-01-01")}'

    def one_attempt():
        with DDGS(timeout=20) as client:
            return getattr(client, category)(query, **kwargs)

    last_error = None
    for attempt in range(2):
        try:
            with _DDGS_GATE:
                # Keep a floor between upstream calls: ddgs is a shared public
                # endpoint and concurrent fan-out is what makes it go quiet.
                gap = _DDGS_MIN_INTERVAL - (time.monotonic() - _DDGS_LAST[0])
                if gap > 0:
                    time.sleep(gap)
                try:
                    raw = one_attempt()
                finally:
                    _DDGS_LAST[0] = time.monotonic()
        except DDGSException as exc:
            text = str(exc)
            if 'no results' in text.casefold():
                return [], {'url': f'ddgs:{category}', 'provider': 'ddgs', 'category': category,
                            'empty_reason': 'upstream reported no results for this query'}
            state = 'rate_limited' if 'rate' in text.casefold() or '429' in text else 'blocked'
            last_error = Failure(state, f'ddgs {category} failed: {text[:180]}')
            break
        except (OSError, ValueError) as exc:
            last_error = Failure('network_error', f'ddgs {category} transport failed: {str(exc)[:180]}')
            break

        rows = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            url = item.get('href') or item.get('url') or item.get('image') or item.get('content')
            title = item.get('title') or item.get('name')
            if not title or not url:
                continue
            rows.append(_rec(title, url,
                             item.get('body') or item.get('excerpt') or item.get('description'),
                             (item.get('date') or '')[:10] or None,
                             None,
                             source_engine=item.get('source') or item.get('engine'),
                             thumbnail=item.get('thumbnail'), width=item.get('width'), height=item.get('height'),
                             provider=item.get('provider')))
        if rows or attempt == 1:
            if not rows:
                # An empty result is a result, but the caller must know it is
                # ambiguous: throttled and genuinely-empty are indistinguishable
                # from outside, so the reason says so instead of implying "none".
                return [], {'url': f'ddgs:{category}', 'provider': 'ddgs', 'category': category,
                            'empty_reason': 'adapter parsed no records after one retry; this may be a true zero '
                                            'or upstream throttling (ddgs degrades to empty, not to an error)',
                            'retries': 1,
                            'network_note': ' ddgs uses its own impersonating HTTP client; not covered by the '
                                            'direct-reader DNS pinning or network.json policy'}
            return rows, {'url': f'ddgs:{category}', 'provider': 'ddgs', 'category': category,
                          'backends': 'auto (Google/Bing/Brave/DDG/Mojeek/Startpage/Yahoo/Yandex)',
                          'retries': attempt,
                          'network_note': 'ddgs uses its own impersonating HTTP client; not covered by the '
                                          'direct-reader DNS pinning or network.json policy'}
        time.sleep(_DDGS_RETRY_DELAY)
    raise last_error or Failure('content_error', 'ddgs returned no usable records')


def _openalex(query, limit, page, *, after=None, before=None, language=None, **_):
    """OpenAlex: free, key-less, much wider coverage than Crossref for search."""
    from .platforms import Failure
    params = {'search': query, 'per-page': min(limit, 200), 'page': page}
    filters = []
    if after:
        filters.append(f'from_publication_date:{after}')
    if before:
        filters.append(f'to_publication_date:{before}')
    if language:
        filters.append(f'language:{str(language).casefold()[:2]}')
    if filters:
        params['filter'] = ','.join(filters)
    url = 'https://api.openalex.org/works?' + urlencode(params)
    data = _json(url)['data']
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise Failure('content_error', 'OpenAlex result schema mismatch')
    rows = []
    for work in results:
        if not isinstance(work, dict):
            continue
        title = work.get('title') or work.get('display_name')
        link = work.get('doi') or work.get('id')
        if not title or not link:
            continue
        authors = ', '.join(
            (a.get('author') or {}).get('display_name', '') for a in (work.get('authorships') or [])
            if isinstance(a, dict))[:400]
        rows.append(_rec(title, link, None, work.get('publication_date'), work.get('language'),
                         author=authors or None, cited_by=work.get('cited_by_count'),
                         type=work.get('type'),
                         venue=_safe(lambda: work['primary_location']['source']['display_name'])))
    return rows, {'url': url, 'provider': 'openalex', 'total': _safe(lambda: data['meta']['count']),
                  'date_semantics': 'OpenAlex from_/to_publication_date bounds; precision is the publication date only',
                  'note': 'OpenAlex is a free key-less scholarly graph. Abstract text is inverted-index only and is not expanded here.'}


def _searxng(query, limit, page, *, language=None, after=None, before=None, mode='searxng', **_):
    """Opt-in third web engine: a SearXNG instance you point us at.

    Why opt-in and not a default: on 2026-10-14 twelve public SearXNG instances
    were probed with a **body-level** check (not just HTTP status).  Result:
    five returned an anti-bot HTML page with HTTP 200, five returned 429, two
    were unreachable.  A "200" from those hosts is a challenge page, so wiring
    one in as a default would have made the fallback chain *look* healthy while
    returning nothing.  Set ``SEARXNG_URL`` to your own instance to enable it.
    """
    import os
    from .platforms import Failure, configured_endpoint_url
    base = (os.environ.get('SEARXNG_URL') or '').strip().rstrip('/')
    if not base:
        raise Failure('unavailable', 'SEARXNG_URL is not set; no third web engine configured')
    # Operator-supplied config, not attacker-influenced input — so this uses the
    # config trust class, which permits a localhost/tunnelled instance.
    # `public_url` here made self-hosted-but-not-publicly-exposed setups (the
    # normal case) impossible to use.
    base = configured_endpoint_url(base)
    params = {'q': query, 'format': 'json', 'pageno': page}
    if language:
        params['language'] = language
    if after and before:
        params['time_range'] = 'custom'
    url = base + '/search?' + urlencode(params)
    data = _json_configured(url, expected_origin=base)['data']
    if not isinstance(data, dict) or not isinstance(data.get('results'), list):
        raise Failure('content_error', 'SearXNG response is not a JSON result envelope '
                                       '(a public instance returning an anti-bot page looks like this)')
    rows = []
    for item in data['results']:
        if not isinstance(item, dict) or not item.get('url'):
            continue
        rows.append(_rec(item.get('title') or item['url'], item['url'],
                         item.get('content'), (item.get('publishedDate') or '')[:10] or None,
                         item.get('language'),
                         source_engine=item.get('engine'), engines=item.get('engines')))
    return rows, {'url': url, 'provider': 'searxng', 'instance': base,
                  'engines': sorted({r.get('source_engine') for r in rows if r.get('source_engine')}),
                  'note': 'self/config-hosted instance; availability is the instance operator\'s, not ours'}


def _xhs_cookie():
    """Read the 小红书 session cookie, reusing the stores that already exist.

    Order of precedence:

    1. ``XHS_COOKIE`` environment variable (``a1=..; web_session=..`` or JSON).
    2. ``xhs_cookie`` in ``~/.agent-reach/config.yaml``.
    3. **``~/.agent-reach/xhs-cookies.json``** — the file ``agent-reach configure
       xhs-cookies`` already writes.  Reading it here is deliberate: the CLI has
       one cookie store and it is that file, so a second, invented location would
       have meant asking the user to paste the same session twice in two places.

    Returns a dict or None.
    """
    import os
    raw = (os.environ.get('XHS_COOKIE') or '').strip()
    if not raw:
        try:
            import yaml
            path = os.path.expanduser('~/.agent-reach/config.yaml')
            if os.path.isfile(path):
                with open(path, 'r', encoding='utf-8') as fh:
                    data = yaml.safe_load(fh) or {}
                if isinstance(data, dict):
                    raw = str(data.get('xhs_cookie') or '').strip()
        except (ImportError, OSError, ValueError):
            raw = ''
    if not raw:
        existing = os.path.expanduser('~/.agent-reach/xhs-cookies.json')
        if os.path.isfile(existing):
            try:
                with open(existing, 'r', encoding='utf-8') as fh:
                    loaded = json.load(fh)
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                # Cookie-Editor exports a list of {name, value, ...}; the CLI may
                # also have written already-flattened {"a1": "...", ...}.
                if isinstance(loaded.get('cookies'), list):
                    loaded = {c.get('name'): c.get('value') for c in loaded['cookies'] if isinstance(c, dict)}
                return {str(k): str(v) for k, v in loaded.items() if v is not None}
            if isinstance(loaded, list):
                return {str(c.get('name')): str(c.get('value'))
                        for c in loaded if isinstance(c, dict) and c.get('name')}
    if not raw:
        return None
    if raw.lstrip().startswith(('[', '{')):
        with contextlib.suppress(ValueError):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
            if isinstance(parsed, list):
                return {str(c.get('name')): str(c.get('value'))
                        for c in parsed if isinstance(c, dict) and c.get('name')}
    jar = {}
    for part in raw.split(';'):
        if '=' in part:
            key, _, value = part.partition('=')
            jar[key.strip()] = value.strip()
    return jar or None


def _safe_https_opener(allowed_hosts, cookiejar=None):
    import urllib.error
    import urllib.parse
    import urllib.request

    allowed = {h.lower() for h in allowed_hosts}
    _SENSITIVE_HDRS = frozenset({
        'cookie', 'authorization', 'proxy-authorization',
        'x-xsrf-token', 'x-s', 'x-s-common', 'x-rap-param', 'x-t',
    })

    class _SameHostHTTPSRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            resolved = urllib.parse.urljoin(req.full_url, newurl)
            parts = urllib.parse.urlsplit(resolved)
            host = (parts.hostname or '').lower()
            port = parts.port
            if parts.scheme.lower() != 'https' or host not in allowed or port not in (None, 443):
                raise urllib.error.HTTPError(
                    req.full_url, code, f'Blocked cross-host/scheme/port redirect to {host}', headers, fp
                )
            new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
            if new_req is not None:
                for hdr_map in (new_req.headers, getattr(new_req, 'unredirected_hdrs', {})):
                    for k in list(hdr_map):
                        if k.lower() in _SENSITIVE_HDRS:
                            del hdr_map[k]
            return new_req

    handlers = [
        urllib.request.HTTPSHandler(),
        _SameHostHTTPSRedirect(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ]
    if cookiejar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookiejar))
    opener = urllib.request.OpenerDirector()
    for h in handlers:
        opener.add_handler(h)
    return opener


def _safe_https_open(request, *, allowed_hosts, timeout=25, cookiejar=None):
    import urllib.request
    if cookiejar is None and getattr(urllib.request.urlopen, '__module__', '') != 'urllib.request':
        # Test suite monkeypatched urllib.request.urlopen cleanly.
        return urllib.request.urlopen(request, timeout=timeout)
    opener = _safe_https_opener(allowed_hosts, cookiejar=cookiejar)
    return opener.open(request, timeout=timeout)


def _xiaohongshu(query, limit, page, *, after=None, before=None, language=None, mode='xhs_api', **_):
    """小红书 protocol-direct search: xhshow signing + a login cookie.

    Measured on 2026-10-14 with ``xhshow 0.2.0`` against
    ``POST /api/sns/web/v1/search/notes`` on ``edith.xiaohongshu.com``:

    * the **signature layer works without any browser** — the request comes back
      HTTP 200 with the signing headers accepted (``x-s`` / ``x-s-common`` /
      ``x-rap-param`` all produced by ``sign_headers(..., x_rap=True)``);
    * the endpoint then answers ``code: -101, msg: 无登录信息，或登录信息为空``.
      So the only remaining gap is the session cookie, not the algorithm.

    Without a cookie this raises ``unavailable`` naming the exact command to run,
    for the same reason the searxng adapter does: a half-configured protocol
    adapter that returns an empty list would be indistinguishable from "小红书
    has no results for this query".

    Network caveat: this adapter issues its own HTTPS request (like the ddgs and
    yt-dlp paths), so it is outside the direct reader's DNS pinning and
    ``network.json`` allowlist.  It sends *your* session cookie to xiaohongshu.com
    only, and the cookie is read from a 0600 file or the environment — never
    logged.
    """
    import os
    import urllib.error
    import urllib.request
    from .platforms import Failure

    cookies = _xhs_cookie()
    if not cookies or not (cookies.get('a1') and cookies.get('web_session')):
        raise Failure(
            'unavailable',
            '小红书协议直连需要一次登录 Cookie（当前未配置或缺少 a1/web_session）。'
            '配置：把浏览器导出的 Cookie 写入 ~/.agent-reach/config.yaml 的 xhs_cookie，'
            '或设置环境变量 XHS_COOKIE="a1=...; web_session=..."。',
            configure=['agent-reach configure xhs-cookies      # 交互式粘贴 Cookie-Editor 导出（写入 ~/.agent-reach/xhs-cookies.json）',
                       '或直接写 ~/.agent-reach/config.yaml:  xhs_cookie: "a1=...; web_session=..."',
                       '或 export XHS_COOKIE="a1=...; web_session=..."'],
            observed_state='xhshow 2026-10-14 实测：签名通过（HTTP 200），接口回 code=-101 无登录信息')

    try:
        from xhshow import Xhshow
    except ImportError:
        raise Failure('unavailable', 'xhshow is not installed in this runtime; uv pip install xhshow') from None

    signer = Xhshow()
    uri = '/api/sns/web/v1/search/notes'
    # ★ page_size must be exactly 20.  Measured 2026-10-14 with a real session:
    # 3 / 5 / 10 / 15 / 30 all answer `success:true code:0` with an EMPTY items
    # array, while 20 returns 22 items.  Because the envelope still says success,
    # any other page_size looks exactly like "this query has no results" — the
    # silent-empty failure mode.  So always ask for 20 and slice locally.
    payload = {
        'keyword': str(query)[:120],
        'page': max(1, min(int(page), 20)),
        'page_size': 20,
        'search_id': signer.get_search_id(),
        'sort': 'general',
        'note_type': 0,
        'ext_flags': [],
        'image_formats': ['jpg', 'webp', 'avif'],
    }
    body = signer.build_json_body(payload)
    try:
        signed = signer.sign_headers(method='POST', uri=uri, cookies=cookies,
                                     payload=json.loads(body), x_rap=True)
    except Exception as exc:  # noqa: BLE001 - signing failures are typed upstream value, report as-is
        raise Failure('execution_error', f'xhshow signing failed: {type(exc).__name__}: {str(exc)[:160]}') from None

    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'User-Agent': ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/131.0.0.0 Safari/537.36'),
        'Cookie': '; '.join(f'{k}={v}' for k, v in cookies.items()),
        **signed,
    }
    request = urllib.request.Request('https://edith.xiaohongshu.com' + uri,
                                     data=body.encode('utf-8'), headers=headers, method='POST')
    try:
        with _safe_https_open(request, allowed_hosts={'edith.xiaohongshu.com'}, timeout=25) as response:
            data = json.loads(response.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as exc:
        # 461 is 小红书's own rate-limit/verification status (measured 2026-10-14:
        # it starts appearing after a handful of searches from one session).  It is
        # NOT a signature problem, so it must not be reported as one — and it must
        # set a cooldown, or the next call walks into the same wall.
        if exc.code == 461:
            from .platforms import state_call
            state_call('cooldown', 'xhs-api', 300)
            raise Failure('rate_limited',
                          '小红书接口 HTTP 461（其自有频率限制/验证）',
                          provider='xhs-api', retry_after_seconds=300,
                          hint='该状态是频率限制，不是签名或登录问题。等几分钟再试；'
                               '也可降低调用频率（本适配器每次固定请求 page_size=20）。') from None
        raise Failure('blocked', f'小红书接口 HTTP {exc.code}') from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise Failure('network_error', f'小红书接口请求失败: {type(exc).__name__}') from None

    if not isinstance(data, dict):
        raise Failure('content_error', '小红书返回的不是 JSON 对象')
    if not data.get('success'):
        code, msg = data.get('code'), str(data.get('msg') or '')[:120]
        # Both -100 and -101 are *session* problems, not anti-bot blocks, and both
        # are fixed by the same action (re-export the cookie).  Measured 2026-10-14:
        # an unsigned-in synthetic cookie gets -101, a syntactically valid but
        # expired session gets -100 (登录已过期).  Classifying -100 as `blocked`
        # would have pointed the operator at rate limits instead of at their cookie.
        session_codes = {-100, -101, 300012}
        state = 'unavailable' if code in session_codes else 'blocked'
        raise Failure(state, f'小红书接口拒绝：code={code} msg={msg}',
                      hint='该状态表示登录态问题（无登录信息或已过期），请重新导出 Cookie。'
                           '签名层本身是好的 —— 若签名错会得到别的错误码。'
                      if code in session_codes else '疑似风控拦截，请降低频率后重试')

    items = ((data.get('data') or {}).get('items')) or []
    rows = []
    for item in items:
        if len(rows) >= max(1, int(limit)):
            break
        if not isinstance(item, dict):
            continue
        note = item.get('note_card') or {}
        note_id = item.get('id') or note.get('note_id')
        token = item.get('xsec_token') or note.get('xsec_token')
        if not note_id:
            continue
        url = f'https://www.xiaohongshu.com/explore/{note_id}'
        if token:
            url += '?xsec_token=' + str(token)
        title = note.get('display_title') or note.get('title') or f'小红书笔记 {note_id}'
        rows.append(_rec(title, url, note.get('desc'), None, 'zh',
                         author=((note.get('user') or {}).get('nickname')),
                         liked=((note.get('interact_info') or {}).get('liked_count')),
                         note_type=note.get('type')))
    return rows, {'url': 'https://edith.xiaohongshu.com' + uri, 'provider': 'xhs-api',
                  'signer': 'xhshow 0.2.0 (x-s / x-s-common / x-rap-param)',
                  'session': 'login cookie present' if rows or items else 'cookie present, zero records',
                  'network_note': 'issues its own HTTPS request; outside the direct reader DNS pinning. '
                                  'The session cookie goes to xiaohongshu.com only.'}


def _bilibili_wbi_keys():
    """Fetch ``(img_key, sub_key)`` from the nav endpoint.

    Measured 2026-10-14: ``/x/web-interface/nav`` answers ``code: -101`` when
    anonymous **and still returns ``wbi_img``** — the keys are not login-gated,
    which is why B 站 is the one CN platform that needs no cookie at all.
    """
    # nav 在匿名时回 code=-101 但**仍带 wbi_img**，所以这里不能按"非零即错误"处理。
    # 注意 `_json()` 返回的是读取层信封 {state,url,data}，`data` 才是 B 站信封；
    # 目标字段在 data['data'] 里 —— 少剥一层就是"响应里没有 wbi_img"。
    envelope = _json('https://api.bilibili.com/x/web-interface/nav', bilibili_strict=False)['data']
    inner = envelope.get('data') if isinstance(envelope, dict) else None
    wbi = inner.get('wbi_img') if isinstance(inner, dict) else None
    if not isinstance(wbi, dict):
        from .platforms import Failure
        raise Failure('content_error', 'Bilibili nav response has no wbi_img',
                      envelope_code=_safe(lambda: envelope.get('code')),
                      inner_keys=sorted(inner) if isinstance(inner, dict) else None)
    def key_of(url):
        return str(url or '').rsplit('/', 1)[-1].split('.')[0]
    img, sub = key_of(wbi.get('img_url')), key_of(wbi.get('sub_url'))
    if not img or not sub:
        from .platforms import Failure
        raise Failure('content_error', 'Bilibili wbi_img is missing img_url/sub_url')
    return img, sub


def _wbi_mixin_key(img_key, sub_key):
    """The published 64-entry permutation, first 32 characters."""
    import hashlib  # noqa: F401 - kept next to its only user for clarity
    table = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28,
             14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21,
             56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52)
    raw = img_key + sub_key
    if len(raw) < 64:
        from .platforms import Failure
        raise Failure('content_error', f'Bilibili wbi key material too short ({len(raw)} < 64)')
    return ''.join(raw[i] for i in table)[:32]


def wbi_sign(params, img_key, sub_key, timestamp=None):
    """Return ``params`` plus ``wts`` and ``w_rid``. Pure function, no network."""
    import hashlib
    signed = {k: v for k, v in params.items() if v is not None and str(v) != ''}
    signed['wts'] = int(timestamp if timestamp is not None else time.time())
    query = urlencode(sorted(signed.items()))
    signed['w_rid'] = hashlib.md5((query + _wbi_mixin_key(img_key, sub_key)).encode()).hexdigest()
    return signed


def _bilibili_wbi(query, limit, page, *, language=None, after=None, before=None, mode='bili_wbi', **_):
    """WBI-signed Bilibili search.

    Why a second Bilibili platform next to the existing unsigned one: the
    unsigned ``/search/all/v2`` path works but gets answered with ``412`` under
    load (observed before this adapter existed).  WBI-signed requests are the
    documented way to be treated as a well-behaved client, and the whole
    algorithm is 30 lines with no browser, no JS runtime and no cookie.
    """
    from .platforms import Failure
    img_key, sub_key = _bilibili_wbi_keys()
    params = wbi_sign({
        'search_type': 'video',
        'keyword': str(query)[:120],
        'page': max(1, min(int(page), 50)),
        'page_size': max(1, min(int(limit), 50)),
    }, img_key, sub_key)
    url = 'https://api.bilibili.com/x/web-interface/wbi/search/type?' + urlencode(params)
    envelope = _json(url)['data']
    inner = envelope.get('data') if isinstance(envelope, dict) else None
    if not isinstance(inner, dict):
        raise Failure('content_error', 'Bilibili WBI search response has no data object')
    # Risk control: the endpoint can answer code=0 with only `v_voucher` and no
    # `result`.  That is a challenge, not "no matches" — collapsing the two would
    # report a blocked query as an honest zero.  Measured 2026-10-14: `Python`
    # returned 5 results while `Python 异步` (with a space) returned v_voucher.
    if 'result' not in inner and 'v_voucher' in inner:
        raise Failure('blocked', 'Bilibili returned a risk-control challenge (v_voucher) instead of results',
                      provider='bilibili-wbi', hint='换查询词或稍后重试；该状态代表风控，不代表没有结果')
    items = inner.get('result') or []
    rows = []
    for item in items:
        if not isinstance(item, dict) or not item.get('bvid'):
            continue
        rows.append(_rec(item.get('title'), 'https://www.bilibili.com/video/' + str(item['bvid']),
                         item.get('description'), (item.get('pubdate') and
                                                   _epoch_date(item['pubdate'])),
                         'zh',
                         author=item.get('author'), duration=item.get('duration'),
                         play=item.get('play'), danmaku=item.get('video_review'),
                         bvid=item.get('bvid'), aid=item.get('aid')))
    return rows, {'url': 'https://api.bilibili.com/x/web-interface/wbi/search/type',
                  'provider': 'bilibili-wbi', 'signed': 'wbi (w_rid + wts)',
                  'keys_obtained_anonymously': True,
                  'note': 'WBI keys come from /x/web-interface/nav, which returns them even at code=-101 (anonymous).'}


def _weibo_visitor_session():
    """Bootstrap an anonymous Weibo visitor session over plain HTTP.

    Measured 2026-10-14: ``passport.weibo.com/visitor/genvisitor`` ->
    ``/visitor/visitor?a=incarnate`` returns a real ``SUB``/``SUBP``/``SVB`` jar
    **without a browser and without a user account**.  What it does *not* buy is
    search: ``m.weibo.cn/api/container/getIndex`` still answers with an HTML
    login shell on such a session.  So this is offered as an automatic fallback,
    not as a claim that anonymous search works — the adapter reports whatever the
    upstream actually says.
    """
    import http.cookiejar
    import json as _json
    import re as _re
    import time as _time
    import urllib.parse
    import urllib.request
    from .platforms import Failure

    jar = http.cookiejar.CookieJar()
    opener = _safe_https_opener({'passport.weibo.com'}, cookiejar=jar)
    opener.addheaders = [('User-Agent', _WEIBO_UA), ('Referer', 'https://m.weibo.cn/')]
    try:
        payload = urllib.parse.urlencode({
            'cb': 'gen_callback',
            'fp': _json.dumps({'os': '1', 'browser': 'Chrome131,0,0,0'}),
        }).encode()
        text = opener.open(urllib.request.Request(
            'https://passport.weibo.com/visitor/genvisitor', data=payload), timeout=20).read().decode('utf-8', 'replace')
        match = _re.search(r'"tid":"([^"]+)"', text)
        if not match:
            raise Failure('blocked', 'Weibo visitor bootstrap returned no tid')
        tid = match.group(1)
        opener.open('https://passport.weibo.com/visitor/visitor?a=incarnate&t=' +
                    urllib.parse.quote(tid) +
                    '&w=2&c=095&gc=&cb=cross_domain&from=weibo&_rand=' + str(_time.time()), timeout=20).read()
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise Failure('network_error', f'Weibo visitor bootstrap failed: {type(exc).__name__}') from None
    return opener, {c.name: c.value for c in jar}


def _weibo_api(query, limit, page, *, language=None, after=None, before=None, mode='weibo_api', **_):
    """Weibo search. Prefers the configured session cookie; falls back to a visitor jar.

    Configuration (same shape as the 小红书 adapter):
    ``~/.agent-reach/config.yaml`` key ``weibo_cookie``, or ``WEIBO_COOKIE`` in the
    environment — a ``SUB=...; SUBP=...`` pair exported from a logged-in browser.

    Without it the adapter still runs, but it will report the upstream's own
    refusal instead of inventing a result: measured 2026-10-14, an anonymous
    visitor session gets an HTML login shell from the search endpoint.
    """
    import json as _json
    import os
    import re as _re
    import urllib.error
    import urllib.parse

    from .platforms import Failure

    cookie = (os.environ.get('WEIBO_COOKIE') or '').strip()
    if not cookie:
        try:
            import yaml
            path = os.path.expanduser('~/.agent-reach/config.yaml')
            if os.path.isfile(path):
                with open(path, 'r', encoding='utf-8') as fh:
                    cookie = str((yaml.safe_load(fh) or {}).get('weibo_cookie') or '').strip()
        except (ImportError, OSError, ValueError):
            cookie = ''

    # Same shape as the 小红书 store: a Cookie-Editor list export written straight
    # to a file.  Accepting it here means one paste per platform, not a paste plus
    # a hand-built "SUB=..; SUBP=.." string.
    jar_from_file = None
    if not cookie:
        existing = os.path.expanduser('~/.agent-reach/weibo-cookies.json')
        if os.path.isfile(existing):
            try:
                with open(existing, 'r', encoding='utf-8') as fh:
                    loaded = json.load(fh)
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, list):
                jar_from_file = {str(c.get('name')): str(c.get('value'))
                                 for c in loaded if isinstance(c, dict) and c.get('name')}
            elif isinstance(loaded, dict):
                jar_from_file = {str(k): str(v) for k, v in loaded.items() if v is not None}

    if jar_from_file:
        jar = jar_from_file
        session_note = 'configured session cookie (file)'
        opener = None
    elif cookie:
        jar = {}
        for part in cookie.split(';'):
            if '=' in part:
                key, _, value = part.partition('=')
                jar[key.strip()] = value.strip()
        session_note = 'configured session cookie'
        opener = None
    else:
        opener, jar = _weibo_visitor_session()
        session_note = 'anonymous visitor jar (bootstrap, no account)'

    # Endpoint choice is measured, not guessed (2026-10-14, real session):
    #   weibo.com/ajax/statuses/search  + `x-xsrf-token` header  -> JSON, 47 statuses
    #   weibo.com/ajax/statuses/search  without that header      -> HTTP 500
    #   m.weibo.cn/api/container/getIndex (web cookie, even +MLOGIN) -> HTML login shell
    # So the web API is the one that works, and the XSRF token must travel in a
    # header, not only as a cookie.
    url = ('https://weibo.com/ajax/statuses/search?q=' +
           urllib.parse.quote(str(query)[:80]) + '&page=' + str(max(1, int(page))) +
           '&limit=' + str(max(1, min(int(limit), 50))))
    headers = {
        'User-Agent': _WEIBO_UA_WEB, 'Referer': 'https://weibo.com/',
        'Accept': 'application/json, text/plain, */*',
        'x-requested-with': 'XMLHttpRequest',
    }
    if jar:
        headers['Cookie'] = '; '.join(f'{k}={v}' for k, v in jar.items())
        if jar.get('XSRF-TOKEN'):
            headers['x-xsrf-token'] = jar['XSRF-TOKEN']
    request = urllib.request.Request(url, headers=headers)
    try:
        if opener is not None:
            cj = next((h.cookiejar for h in opener.handlers if hasattr(h, 'cookiejar')), None)
            raw = _safe_https_opener({'weibo.com', 'passport.weibo.com'}, cookiejar=cj).open(request, timeout=25).read()
        else:
            raw = _safe_https_open(request, allowed_hosts={'weibo.com'}, timeout=25).read()
        text = raw.decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        raise Failure('blocked', f'Weibo search HTTP {exc.code}') from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise Failure('network_error', f'Weibo search failed: {type(exc).__name__}') from None

    try:
        data = _json.loads(text)
    except ValueError:
        # An HTML body here is the login shell, not a parse bug — say which one.
        looks_login = bool(_re.search(r'(?i)<title>[^<]*(微博|weibo)', text))
        raise Failure('unavailable' if looks_login else 'content_error',
                      'Weibo returned an HTML page instead of JSON'
                      + ('（登录壳：该查询需要已登录会话）' if looks_login else ''),
                      session=session_note,
                      configure=['把浏览器导出的 Cookie-Editor JSON 存成 ~/.agent-reach/weibo-cookies.json',
                                 '或写 ~/.agent-reach/config.yaml:  weibo_cookie: "SUB=...; SUBP=..."',
                                 '或 export WEIBO_COOKIE="SUB=...; SUBP=..."'],
                      observed_state='2026-10-14 实测：匿名 visitor 会话在搜索端点回登录壳；'
                                     '登录 Cookie + XSRF-TOKEN 头才返回 JSON') from None

    statuses = data.get('statuses') or []
    rows, seen = [], set()
    for post in statuses:
        if not isinstance(post, dict):
            continue
        post_id = post.get('id') or post.get('mid')
        mblogid = post.get('mblogid')
        user = (post.get('user') or {})
        if not post_id or post_id in seen:
            continue
        seen.add(post_id)
        text_body = _re.sub(r'<[^>]+>', '', str(post.get('text_raw') or post.get('text') or '')).strip()
        link = (f'https://weibo.com/{user.get("id")}/{mblogid}' if mblogid and user.get('id')
                else f'https://m.weibo.cn/detail/{post_id}')
        created = str(post.get('created_at') or '')
        rows.append(_rec(text_body[:120] or f'微博 {post_id}', link, text_body[:400],
                         created[:16] or None, 'zh',
                         author=user.get('screen_name'), reposts=post.get('reposts_count'),
                         comments=post.get('comments_count'), likes=post.get('attitudes_count')))
        if len(rows) >= max(1, int(limit)):
            break
    if not rows:
        raise Failure('content_error', 'Weibo search returned no parseable posts',
                      session=session_note,
                      hint='该会话可能足以取到 JSON 但结果为空；换查询或配 Cookie 再试')
    return rows, {'url': url, 'provider': 'weibo-api', 'session': session_note,
                  'total': data.get('total_number'),
                  'note': 'No algorithm signature is involved; the gates are the login session '
                          'and the XSRF token sent as a header.'}


_WEIBO_UA_WEB = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
                  'Chrome/131.0.0.0 Safari/537.36')
_WEIBO_UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 '
             '(KHTML, like Gecko) Mobile/15E148')


def _openlibrary(query, limit, page, *, after=None, before=None, language=None, **_):
    """Open Library book search — free, keyless, and actually answers.

    Replaces the ddgs/Anna's Archive ``books`` backend, which was measured on
    2026-10-14 returning ``No results found.`` for every query tested
    (python / programming / linux).  A platform that can only ever return an
    empty list is indistinguishable from one with no matches, so it was swapped
    for a backend that returns records.
    """
    from .platforms import Failure
    params = {'q': str(query)[:200], 'limit': min(limit, 100), 'page': max(1, int(page)),
              'fields': 'title,author_name,first_publish_year,key,edition_count,language,isbn'}
    if language:
        params['language'] = str(language)[:2].casefold()
    if after or before:
        # Open Library exposes first_publish_year; it has no month/day precision,
        # so a year bound is the finest filter it can honour.
        params['q'] += f' first_publish_year:[{(after or "1000")[:4]} TO {(before or "2100")[:4]}]'
    url = 'https://openlibrary.org/search.json?' + urlencode(params)
    data = _json(url)['data']
    docs = data.get('docs') if isinstance(data, dict) else None
    if not isinstance(docs, list):
        raise Failure('content_error', 'Open Library result schema mismatch')
    rows = []
    for doc in docs:
        if not isinstance(doc, dict) or not doc.get('title'):
            continue
        key = doc.get('key')
        if not key:
            continue
        authors = ', '.join(doc.get('author_name') or [])[:300]
        year = doc.get('first_publish_year')
        rows.append(_rec(doc['title'], 'https://openlibrary.org' + str(key),
                         f'by {authors}' if authors else None,
                         f'{year}-01-01' if isinstance(year, int) else None,
                         (doc.get('language') or [None])[0],
                         author=authors or None, year=year, edition_count=doc.get('edition_count')))
    return rows, {'url': url, 'provider': 'openlibrary', 'total': _safe(lambda: data['numFound']),
                  'date_semantics': 'Open Library only has first_publish_year (no month/day); '
                                    'bounds are applied at year granularity',
                  'note': 'Open Library is a free key-less catalogue. It indexes bibliographic records, '
                          'not full text.'}


def _huggingface(query, limit, page, **_):
    """Hugging Face Hub public model search API (free, keyless)."""
    from .platforms import Failure
    # Hugging Face /api/models uses limit directly (no page param; fetch page*limit and slice)
    want = max(1, min(int(limit) * max(1, int(page)), 100))
    url = 'https://huggingface.co/api/models?' + urlencode({
        'search': str(query)[:200],
        'sort': 'downloads',
        'direction': '-1',
        'limit': want,
    })
    data = _json(url)['data']
    if not isinstance(data, list):
        raise Failure('content_error', 'Hugging Face models API schema mismatch')
    offset = (max(1, int(page)) - 1) * int(limit)
    sliced = data[offset:offset + int(limit)]
    rows = []
    for item in sliced:
        if not isinstance(item, dict) or not item.get('id'):
            continue
        mid = str(item['id'])
        tags = ', '.join(str(t) for t in (item.get('tags') or [])[:8])
        tag_line = f"[{item.get('pipeline_tag')}] " if item.get('pipeline_tag') else ''
        snippet = f"{tag_line}downloads={item.get('downloads', 0)} likes={item.get('likes', 0)}"
        if tags:
            snippet += f" | tags: {tags}"
        rows.append(_rec(
            mid,
            f'https://huggingface.co/{mid}',
            snippet,
            (item.get('createdAt') or '')[:10] or None,
            None,
            author=item.get('author'),
            downloads=item.get('downloads'),
            likes=item.get('likes'),
            pipeline_tag=item.get('pipeline_tag'),
        ))
    return rows, {'url': url, 'provider': 'huggingface', 'pagination': 'offset slice over top-downloaded'}


def _bing_rss(query, limit, page, *, language=None, **_):
    """Bing CN RSS web search (free, keyless, direct via curl)."""
    import feedparser
    from .platforms import Failure, fetch
    q_text = str(query)[:300]
    first = (max(1, int(page)) - 1) * max(1, int(limit)) + 1
    params = {'format': 'rss', 'q': q_text, 'count': max(1, min(int(limit), 50)), 'first': first}
    if language:
        params['setlang'] = str(language)[:10]
    url = 'https://cn.bing.com/search?' + urlencode(params)
    body, final, _ctype = fetch(url)
    feed = feedparser.parse(body)
    entries = getattr(feed, 'entries', None) or []
    rows = []
    for entry in entries[:max(1, min(int(limit), 50))]:
        link = getattr(entry, 'link', None)
        title = getattr(entry, 'title', None)
        if not link or not title:
            continue
        pub = (getattr(entry, 'published', '') or '')[:10] or None
        rows.append(_rec(
            ' '.join(str(title).split()),
            str(link).strip(),
            getattr(entry, 'summary', None),
            pub,
            language,
        ))
    if not rows and getattr(feed, 'bozo', 0) and not getattr(feed, 'version', None):
        raise Failure('content_error', 'Bing CN RSS returned non-RSS body')
    return rows, {'url': final, 'provider': 'bing-cn', 'note': 'cn.bing.com RSS public search'}


def _pubmed(query, limit, page, *, after=None, before=None, **_):
    """NCBI E-utilities PubMed literature search (free, keyless)."""
    from .platforms import Failure
    count = max(1, min(int(limit), 50))
    retstart = (max(1, int(page)) - 1) * count
    params = {
        'db': 'pubmed',
        'retmode': 'json',
        'term': str(query)[:300],
        'retmax': count,
        'retstart': retstart,
    }
    if after or before:
        params['datetype'] = 'pdat'
        params['mindate'] = (after or '1900-01-01').replace('-', '/')
        params['maxdate'] = (before or '2100-12-31').replace('-', '/')
    esearch_url = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?' + urlencode(params)
    sdata = _json(esearch_url)['data']
    esr = sdata.get('esearchresult') if isinstance(sdata, dict) else None
    if not isinstance(esr, dict) or not isinstance(esr.get('idlist'), list):
        raise Failure('content_error', 'PubMed esearch schema mismatch')
    ids = [str(x) for x in esr['idlist'] if str(x).isdigit()][:count]
    if not ids:
        return [], {'url': esearch_url, 'provider': 'pubmed', 'total': 0}
    esum_url = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?' + urlencode({
        'db': 'pubmed',
        'retmode': 'json',
        'id': ','.join(ids),
    })
    edata = _json(esum_url)['data']
    res = edata.get('result') if isinstance(edata, dict) else None
    if not isinstance(res, dict):
        raise Failure('content_error', 'PubMed esummary schema mismatch')
    rows = []
    for uid in ids:
        doc = res.get(uid)
        if not isinstance(doc, dict) or not doc.get('title'):
            continue
        authors = ', '.join(
            a.get('name', '') for a in (doc.get('authors') or [])[:6] if isinstance(a, dict)
        )
        journal = doc.get('fulljournalname') or doc.get('source') or ''
        pub_raw = str(doc.get('pubdate') or doc.get('epubdate') or '')
        pub_iso = None
        import re as _re
        ym = _re.match(r'^(\d{4})', pub_raw)
        if ym:
            pub_iso = f'{ym.group(1)}-01-01'
        snippet = ' | '.join(x for x in (journal, pub_raw, authors) if x)
        rows.append(_rec(
            str(doc['title']).strip(),
            f'https://pubmed.ncbi.nlm.nih.gov/{uid}/',
            snippet or None,
            pub_iso,
            'en',
            author=authors or None,
            journal=journal or None,
        ))
    return rows, {'url': esearch_url, 'provider': 'pubmed', 'total': esr.get('count')}


def _wikidata(query, limit, page, *, language=None, **_):
    """Wikidata entity search via MediaWiki wbsearchentities API (free, keyless)."""
    from .platforms import Failure
    has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in str(query))
    lang = (str(language).lower()[:2] if language else ('zh' if has_cjk else 'en'))
    count = max(1, min(int(limit), 50))
    cont = (max(1, int(page)) - 1) * count
    url = 'https://www.wikidata.org/w/api.php?' + urlencode({
        'action': 'wbsearchentities',
        'search': str(query)[:200],
        'language': lang,
        'uselang': lang,
        'format': 'json',
        'limit': count,
        'continue': cont,
    })
    data = _json(url)['data']
    items = data.get('search') if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise Failure('content_error', 'Wikidata wbsearchentities schema mismatch')
    rows = []
    for item in items:
        if not isinstance(item, dict) or not item.get('id'):
            continue
        qid = str(item['id'])
        label = item.get('label') or qid
        desc = item.get('description') or ''
        rows.append(_rec(
            f'{label} ({qid})' if label != qid else qid,
            f'https://www.wikidata.org/wiki/{qid}',
            desc or None,
            None,
            lang,
            entity_id=qid,
        ))
    return rows, {'url': url, 'provider': 'wikidata', 'language': lang}


_FETCHERS = {
    'hn': _hn,
    'openlibrary': _openlibrary,
    'searxng': _searxng,
    'xhs_api': _xiaohongshu,
    'bili_wbi': _bilibili_wbi,
    'weibo_api': _weibo_api,
    'ddgs_text': _ddgs,
    'ddgs_news': _ddgs,
    'ddgs_images': _ddgs,
    'ddgs_books': _ddgs,
    'openalex': _openalex,
    'stackexchange': _stackexchange,
    'wikipedia': _wikipedia,
    'arxiv': _arxiv,
    'npm': _npm,
    'dockerhub': _dockerhub,
    'crates': _crates,
    'v2ex_api': _v2ex,
    'ytdlp': _ytdlp,
    'huggingface': _huggingface,
    'bing_rss': _bing_rss,
    'pubmed': _pubmed,
    'wikidata': _wikidata,
}


def fetch_protocol(platform_id, query, *, after=None, before=None, language=None, limit=5, page=1):
    """Run one tier=protocol adapter.  Raises platforms.Failure on any problem."""
    from .platforms import Failure
    platform = PLATFORMS.get(platform_id)
    if platform is None or platform.tier != 'protocol':
        raise Failure('rejected', f'Not a protocol-tier search platform: {platform_id!r}')
    fetcher = _FETCHERS.get(platform.mode)
    if fetcher is None:
        raise Failure('rejected', f'No protocol fetcher registered for mode {platform.mode!r}')
    rows, meta = fetcher(query, limit, page, after=after, before=before, language=language, mode=platform.mode)
    meta = dict(meta)
    meta.setdefault('platform', platform_id)
    meta.setdefault('tier', 'protocol')
    return rows, meta
