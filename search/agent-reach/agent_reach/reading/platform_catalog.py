"""Platform declarations and derived schemas for discovery without loading protocol handlers."""

from dataclasses import dataclass, field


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
    specs = {}
    for platform in PLATFORMS.values():
        provider = platform.provider
        if platform.tier != 'protocol' or provider in specs:
            continue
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
