"""L2 Fetch & Browser package (`distill`, `http`, `browsers_fast`, `browsers_crawl`, `browsers_stealth`, `browser_ego`, `shadow_api`, `router`)."""

from wsc.fetch.browser_ego import _EGO_WORKER_JS, fetch_ego
from wsc.fetch.browsers_crawl import crawl_batch_pages, crawl_site_pages, fetch_crawl4ai, map_site
from wsc.fetch.browsers_fast import fetch_cf, fetch_obscura, fetch_pinchtab
from wsc.fetch.browsers_stealth import fetch_batch_stealth, fetch_camoufox, fetch_cloakbrowser, fetch_scrapling
from wsc.fetch.distill import (
    distill_response,
    extract_crawl4ai_schema,
    extract_css,
    extract_defuddle,
    find_alternate_markdown_url,
    html_to_md,
    is_waf_challenge_shell,
    parse_content_signals,
    parse_edge_markdown,
)
from wsc.fetch.http import fetch_http, fetch_robots_raw, fetch_wreq
from wsc.fetch.router import fetch
from wsc.fetch.shadow_api import compile_har_routes, discover_shadow_apis, lookup_shadow_routes, replay_shadow_api, save_shadow_routes
from wsc.kernel.config import run_async
from wsc.kernel.models import Page

# Compatibility aliases used by tests and legacy callers
_fetch_http = fetch_http
_fetch_obscura = fetch_obscura
_parse_edge_markdown = parse_edge_markdown
_find_alternate_markdown_url = find_alternate_markdown_url

__all__ = [
    "Page",
    "_EGO_WORKER_JS",
    "_fetch_http",
    "_fetch_obscura",
    "_find_alternate_markdown_url",
    "_parse_edge_markdown",
    "compile_har_routes",
    "crawl_batch_pages",
    "crawl_site_pages",
    "discover_shadow_apis",
    "distill_response",
    "extract_crawl4ai_schema",
    "extract_css",
    "extract_defuddle",
    "fetch",
    "fetch_batch_stealth",
    "fetch_camoufox",
    "fetch_cf",
    "fetch_cloakbrowser",
    "fetch_crawl4ai",
    "fetch_ego",
    "fetch_http",
    "fetch_obscura",
    "fetch_pinchtab",
    "fetch_robots_raw",
    "fetch_scrapling",
    "fetch_wreq",
    "find_alternate_markdown_url",
    "html_to_md",
    "is_waf_challenge_shell",
    "lookup_shadow_routes",
    "map_site",
    "parse_content_signals",
    "parse_edge_markdown",
    "replay_shadow_api",
    "run_async",
    "save_shadow_routes",
]
