"""L3 declarative 59-platform catalog and intelligent `route_url()` engine recommender."""

from __future__ import annotations

import urllib.parse
from typing import Any

from wsc.kernel.net_guard import NetGuardError, validate_public_url

# 59 declarative platforms across web, code, academic, Chinese/Global social, finance, and developer docs.
PLATFORM_CATALOG: dict[str, dict[str, Any]] = {
    # 1-10: General Web & Knowledge
    "web": {"category": "web", "domain": "", "transport": "federated", "engine": "auto"},
    "wikipedia": {"category": "knowledge", "domain": "wikipedia.org", "transport": "site_search", "engine": "http"},
    "wikihow": {"category": "knowledge", "domain": "wikihow.com", "transport": "site_search", "engine": "http"},
    "quora": {"category": "qa", "domain": "quora.com", "transport": "site_search", "engine": "obscura"},
    "medium": {"category": "articles", "domain": "medium.com", "transport": "site_search", "engine": "obscura"},
    "substack": {"category": "articles", "domain": "substack.com", "transport": "site_search", "engine": "http"},
    "producthunt": {"category": "tech", "domain": "producthunt.com", "transport": "opencli", "engine": "obscura"},
    "rss": {"category": "feeds", "domain": "", "transport": "http", "engine": "http"},
    "archive_org": {"category": "archive", "domain": "web.archive.org", "transport": "site_search", "engine": "http"},
    "commoncrawl": {"category": "archive", "domain": "commoncrawl.org", "transport": "crawl4ai_seeder", "engine": "http"},
    # 11-22: Code, Packages & Engineering
    "github": {"category": "code", "domain": "github.com", "transport": "gh_cli", "engine": "http"},
    "gitlab": {"category": "code", "domain": "gitlab.com", "transport": "site_search", "engine": "http"},
    "npm": {"category": "packages", "domain": "npmjs.com", "transport": "site_search", "engine": "http"},
    "pypi": {"category": "packages", "domain": "pypi.org", "transport": "site_search", "engine": "http"},
    "crates": {"category": "packages", "domain": "crates.io", "transport": "site_search", "engine": "http"},
    "dockerhub": {"category": "packages", "domain": "hub.docker.com", "transport": "site_search", "engine": "obscura"},
    "stackoverflow": {"category": "code", "domain": "stackoverflow.com", "transport": "site_search", "engine": "http"},
    "hackernews": {"category": "tech", "domain": "news.ycombinator.com", "transport": "opencli", "engine": "http"},
    "lobsters": {"category": "tech", "domain": "lobste.rs", "transport": "site_search", "engine": "http"},
    "devto": {"category": "code", "domain": "dev.to", "transport": "site_search", "engine": "http"},
    "mdn": {"category": "docs", "domain": "developer.mozilla.org", "transport": "site_search", "engine": "http"},
    "cloudflare_docs": {"category": "docs", "domain": "developers.cloudflare.com", "transport": "site_search", "engine": "http"},
    # 23-31: Academic, Papers & AI
    "arxiv": {"category": "academic", "domain": "arxiv.org", "transport": "site_search", "engine": "http"},
    "semanticscholar": {"category": "academic", "domain": "semanticscholar.org", "transport": "site_search", "engine": "obscura"},
    "pubmed": {"category": "academic", "domain": "pubmed.ncbi.nlm.nih.gov", "transport": "site_search", "engine": "http"},
    "google_scholar": {"category": "academic", "domain": "scholar.google.com", "transport": "site_search", "engine": "scrapling"},
    "openalex": {"category": "academic", "domain": "openalex.org", "transport": "site_search", "engine": "http"},
    "huggingface": {"category": "ai", "domain": "huggingface.co", "transport": "site_search", "engine": "http"},
    "paperswithcode": {"category": "ai", "domain": "paperswithcode.com", "transport": "site_search", "engine": "http"},
    "openreview": {"category": "academic", "domain": "openreview.net", "transport": "site_search", "engine": "obscura"},
    "acl_anthology": {"category": "academic", "domain": "aclanthology.org", "transport": "site_search", "engine": "http"},
    # 32-46: Chinese Social, Tech & Content
    "zhihu": {"category": "cn_social", "domain": "zhihu.com", "transport": "opencli", "engine": "ego"},
    "xiaohongshu": {"category": "cn_social", "domain": "xiaohongshu.com", "transport": "xhs_cli", "engine": "ego"},
    "bilibili": {"category": "cn_video", "domain": "bilibili.com", "transport": "bili_cli", "engine": "obscura"},
    "weibo": {"category": "cn_social", "domain": "weibo.com", "transport": "opencli", "engine": "ego"},
    "douyin": {"category": "cn_video", "domain": "douyin.com", "transport": "opencli", "engine": "ego"},
    "wechat": {"category": "cn_articles", "domain": "mp.weixin.qq.com", "transport": "site_search", "engine": "scrapling"},
    "v2ex": {"category": "cn_tech", "domain": "v2ex.com", "transport": "opencli", "engine": "http"},
    "juejin": {"category": "cn_tech", "domain": "juejin.cn", "transport": "site_search", "engine": "obscura"},
    "xueqiu": {"category": "cn_finance", "domain": "xueqiu.com", "transport": "opencli", "engine": "ego"},
    "xiaoyuzhou": {"category": "cn_podcast", "domain": "xiaoyuzhoufm.com", "transport": "site_search", "engine": "http"},
    "douban": {"category": "cn_media", "domain": "douban.com", "transport": "site_search", "engine": "scrapling"},
    "sspai": {"category": "cn_tech", "domain": "sspai.com", "transport": "site_search", "engine": "http"},
    "36kr": {"category": "cn_news", "domain": "36kr.com", "transport": "site_search", "engine": "obscura"},
    "ithome": {"category": "cn_news", "domain": "ithome.com", "transport": "site_search", "engine": "http"},
    "boss": {"category": "cn_jobs", "domain": "zhipin.com", "transport": "boss_cli", "engine": "ego"},
    # 47-59: Global Social, Video, News & Finance
    "twitter": {"category": "social", "domain": "x.com", "transport": "twitter_cli", "engine": "obscura"},
    "reddit": {"category": "social", "domain": "reddit.com", "transport": "opencli", "engine": "obscura"},
    "youtube": {"category": "video", "domain": "youtube.com", "transport": "yt_dlp", "engine": "http"},
    "tiktok": {"category": "video", "domain": "tiktok.com", "transport": "opencli", "engine": "scrapling"},
    "instagram": {"category": "social", "domain": "instagram.com", "transport": "site_search", "engine": "ego"},
    "facebook": {"category": "social", "domain": "facebook.com", "transport": "site_search", "engine": "ego"},
    "linkedin": {"category": "jobs", "domain": "linkedin.com", "transport": "mcporter_exa", "engine": "ego"},
    "bluesky": {"category": "social", "domain": "bsky.app", "transport": "site_search", "engine": "http"},
    "mastodon": {"category": "social", "domain": "mastodon.social", "transport": "site_search", "engine": "http"},
    "reuters": {"category": "news", "domain": "reuters.com", "transport": "site_search", "engine": "scrapling"},
    "techcrunch": {"category": "news", "domain": "techcrunch.com", "transport": "site_search", "engine": "http"},
    "sec_edgar": {"category": "finance", "domain": "sec.gov", "transport": "site_search", "engine": "http"},
    "aws_docs": {"category": "docs", "domain": "docs.aws.amazon.com", "transport": "site_search", "engine": "http"},
}

PLATFORM_ALIASES: dict[str, str] = {
    "x": "twitter",
    "xhs": "xiaohongshu",
    "bili": "bilibili",
    "hn": "hackernews",
    "gh": "github",
    "yt": "youtube",
    "so": "stackoverflow",
    "hf": "huggingface",
    "wiki": "wikipedia",
}


def resolve_platform(name: str) -> tuple[str, dict[str, Any]]:
    key = (name or "web").strip().lower()
    canon = PLATFORM_ALIASES.get(key, key)
    if canon in PLATFORM_CATALOG:
        return canon, dict(PLATFORM_CATALOG[canon])
    dom = canon if "." in canon else f"{canon}.com"
    return canon, {"category": "custom", "domain": dom, "transport": "opencli", "engine": "auto"}


def list_all_platforms() -> dict[str, Any]:
    by_cat: dict[str, list[str]] = {}
    for name, info in PLATFORM_CATALOG.items():
        by_cat.setdefault(str(info["category"]), []).append(name)
    return {
        "count": len(PLATFORM_CATALOG),
        "platforms": list(PLATFORM_CATALOG.keys()),
        "aliases": dict(PLATFORM_ALIASES),
        "categories": {k: sorted(v) for k, v in sorted(by_cat.items())},
    }


def route_url(url: str) -> dict[str, Any]:
    """Recommend exact platform, transport, and engine fallback chain for a URL."""
    try:
        clean, _ = validate_public_url(url, resolve_dns=False)
    except NetGuardError as exc:
        return {"ok": False, "error": exc.reason}
    host = (urllib.parse.urlsplit(clean).hostname or "").lower()
    matched = "web"
    meta: dict[str, Any] = PLATFORM_CATALOG["web"]
    for pname, info in PLATFORM_CATALOG.items():
        dom = str(info.get("domain") or "")
        if dom and (host == dom or host.endswith("." + dom)):
            matched, meta = pname, info
            break
    rec = str(meta.get("engine") or "auto")
    chain = [rec, "http", "obscura", "cf", "scrapling", "crawl4ai", "cloakbrowser"] if rec not in {"auto", "http"} else ["http", "obscura", "cf", "scrapling", "crawl4ai", "cloakbrowser"]
    dedup_chain = list(dict.fromkeys(chain))
    return {
        "ok": True,
        "url": clean,
        "platform": matched,
        "category": meta.get("category", "web"),
        "transport": meta.get("transport", "federated"),
        "recommended_engine": rec,
        "chain": dedup_chain,
    }
