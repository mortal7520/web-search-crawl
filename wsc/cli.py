"""Unified thin CLI for WebSearchCrawl v4.0 (`fetch`, `site`, `search`, `doc`, `extract`, `memory`, `vision`, `warc`, `doctor`, `modules`, `audit`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from wsc import __version__
from wsc.config import ensure_utf8_stdio, find_bin, load_modules


def _dump(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wsc", description=f"WebSearchCrawl v{__version__} — OSS-first thin orchestrator")
    p.add_argument("--version", action="version", version=f"web-search-crawl {__version__}")
    sub = p.add_subparsers(dest="cmd")

    pf = sub.add_parser("fetch", help="Fetch URL via auto|http|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox")
    pf.add_argument("url")
    pf.add_argument("--engine", default="auto")
    pf.add_argument("--timeout", type=float, default=35.0)
    pf.add_argument("--proxy", default=None)
    pf.add_argument("--private", action="store_true")
    pf.add_argument("--no-cache", action="store_true")
    pf.add_argument("--respect-robots", action="store_true", help="Check RFC 9309 robots.txt via Scrapy protego")
    pf.add_argument("--warc", default=None, help="Optional ISO 28500 .warc.gz output path")
    pf.add_argument("--json", action="store_true")

    pmap = sub.add_parser("map", help="Discover site URLs via Crawl4AI AsyncUrlSeeder (sitemap+cc + BM25, 0 browser)")
    pmap.add_argument("domain")
    pmap.add_argument("--source", default="sitemap+cc", choices=("sitemap", "cc", "sitemap+cc"))
    pmap.add_argument("--pattern", default="*")
    pmap.add_argument("--query", default="")
    pmap.add_argument("--max-urls", type=int, default=100)

    pbat = sub.add_parser("batch", help="Parallel RAM-bounded batch crawl via Crawl4AI MemoryAdaptiveDispatcher or Scrapling AsyncStealthySession")
    pbat.add_argument("urls", nargs="+")
    pbat.add_argument("--engine", default="crawl4ai", choices=("crawl4ai", "scrapling"))
    pbat.add_argument("--query", default="")
    pbat.add_argument("--concurrency", type=int, default=4)
    pbat.add_argument("--ingest", action="store_true")

    papi = sub.add_parser("apis", help="Discover Shadow XHR/JSON APIs via Scrapling StealthySession network recorder")
    papi.add_argument("url")

    ps = sub.add_parser("site", help="Deep crawl a site via Crawl4AI (BFS / Best-First)")
    ps.add_argument("url")
    ps.add_argument("--depth", type=int, default=2)
    ps.add_argument("--max-pages", type=int, default=20)
    ps.add_argument("--query", default="")
    ps.add_argument("--ingest", action="store_true")

    pq = sub.add_parser("search", help="Federated OSS search (ddgs + openserp + mcporter + opencli + rensa + Qwen3 rerank)")
    pq.add_argument("query")
    pq.add_argument("--platform", default="web")
    pq.add_argument("--limit", type=int, default=10)

    pd = sub.add_parser("doc", help="Convert PDF/Office/Media via pdf_oxide (Rust) / isolated IBM Docling (--deep) / markitdown / yt-dlp")
    pd.add_argument("target")
    pd.add_argument("--deep", action="store_true", help="Use isolated IBM Docling venv for complex table/OCR PDFs")

    pe = sub.add_parser("extract", help="Extract CSS fields via Scrapling (adaptive)")
    pe.add_argument("url")
    pe.add_argument("--css", required=True, help='JSON dict of {"field": "selector"}')
    pe.add_argument("--adaptive", action="store_true")

    pm = sub.add_parser("memory", help="LanceDB native hybrid + BTree + RTX 5070 Ti Qwen3 memory")
    pm.add_argument("action", choices=("search", "ingest", "stats", "optimize"))
    pm.add_argument("arg", nargs="?")
    pm.add_argument("--url", default="")
    pm.add_argument("--title", default="")
    pm.add_argument("--limit", type=int, default=8)

    pv = sub.add_parser("vision", help="CuaDriver live UIA + local RTX 5070 Ti Qwen3-VL click target resolver")
    pv.add_argument("image")
    pv.add_argument("target")
    pv.add_argument("--app", default="", help="Optional window app name for live CuaDriver UIA lookup first (0 GPU)")
    pv.add_argument("--pid", type=int, default=None, help="Optional target process PID for live CuaDriver UIA lookup")
    pv.add_argument("--width", type=int, default=1920)
    pv.add_argument("--height", type=int, default=1080)

    pwt = sub.add_parser("watch", help="Zero-token URL change monitor (SQLite WAL ETag/304 + SHA-256 diff)")
    pwt.add_argument("action", choices=("add", "list", "check"))
    pwt.add_argument("url", nargs="?")
    pwt.add_argument("--label", default="")

    pw = sub.add_parser("warc", help="ISO 28500 WARC replay via official warcio")
    pw.add_argument("path")
    pw.add_argument("--url", default=None)

    sub.add_parser("modules", help="List declarative OSS modules and ACTIVE/DETACHED states")
    sub.add_parser("doctor", help="Inspect installed OSS binaries, Vulkan RTX GPU, models, CuaDriver, Tailnet")
    sub.add_parser("audit", help="Run official Rust `tach check` + SPDX License Firewall")
    return p


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0

    if args.cmd == "fetch":
        from wsc.fetch import fetch

        page = fetch(
            args.url,
            engine=args.engine,
            timeout=args.timeout,
            proxy=args.proxy,
            private=args.private,
            use_cache=not args.no_cache,
            respect_robots=args.respect_robots,
            record_warc=Path(args.warc) if args.warc else None,
        )
        if args.json:
            _dump(page.to_dict())
        else:
            print(page.markdown if page.ok() else f"ERROR ({page.engine}): {page.error}")
        return 0 if page.ok() else 1

    if args.cmd == "map":
        from wsc.crawl_site import map_site

        res = map_site(args.domain, source=args.source, pattern=args.pattern, query=args.query, max_urls=args.max_urls)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "batch":
        if args.engine == "scrapling":
            from wsc.fetch import fetch_batch_stealth

            res = fetch_batch_stealth(args.urls, max_pages=args.concurrency)
        else:
            from wsc.crawl_site import crawl_batch

            res = crawl_batch(args.urls, query=args.query, max_concurrency=args.concurrency, ingest_memory=args.ingest)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "apis":
        from wsc.fetch import discover_shadow_apis

        res = discover_shadow_apis(args.url)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "site":
        from wsc.crawl_site import crawl_site

        res = crawl_site(args.url, max_depth=args.depth, max_pages=args.max_pages, query=args.query, ingest_memory=args.ingest)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "search":
        from wsc.search import federated_search

        res = federated_search(args.query, platform=args.platform, limit=args.limit)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "doc":
        from wsc.extract import convert_document, fetch_media_meta

        t = str(args.target)
        res = fetch_media_meta(t) if t.startswith(("http://", "https://")) else convert_document(t, deep=args.deep)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "extract":
        from wsc.extract import extract_css
        from wsc.fetch import fetch

        page = fetch(args.url)
        if not page.ok():
            _dump({"ok": False, "error": page.error})
            return 1
        _dump({"ok": True, "url": page.url, "fields": extract_css(page.html, selectors=json.loads(args.css), adaptive=args.adaptive)})
        return 0

    if args.cmd == "memory":
        from wsc.memory import MemoryStore

        ms = MemoryStore()
        if args.action == "stats":
            _dump(ms.stats())
            return 0
        if args.action == "optimize":
            _dump(ms.optimize())
            return 0
        if args.action == "search":
            _dump(ms.search(args.arg or "", limit=args.limit))
            return 0
        text = Path(args.arg).read_text(encoding="utf-8", errors="replace") if args.arg and Path(args.arg).is_file() else (args.arg or sys.stdin.read())
        _dump(ms.ingest(url=args.url or "local://manual", title=args.title, markdown=text))
        return 0

    if args.cmd == "vision":
        from wsc.desktop import resolve_click_target

        res = resolve_click_target(
            uia_match=None,
            screenshot_path=args.image if args.image and args.image != "-" else None,
            target_description=args.target,
            width=args.width,
            height=args.height,
            app=args.app,
            pid=args.pid,
        )
        _dump(res)
        return 0 if res.get("found") else 1

    if args.cmd == "watch":
        from wsc.cache import watch_add, watch_list, watch_update
        from wsc.fetch import fetch

        if args.action == "list":
            _dump({"ok": True, "watches": watch_list()})
            return 0
        if args.action == "add":
            if not args.url:
                _dump({"ok": False, "error": "url required"})
                return 2
            _dump(watch_add(args.url, label=args.label))
            return 0
        targets = [args.url] if args.url else [w["url"] for w in watch_list()]
        results = []
        for u in targets:
            pg = fetch(u, engine="auto", use_cache=False)
            if not pg.ok():
                results.append({"url": u, "ok": False, "error": pg.error})
            else:
                upd = watch_update(
                    u,
                    markdown=pg.markdown,
                    etag=str(pg.meta.get("etag") or ""),
                    last_modified=str(pg.meta.get("last_modified") or ""),
                )
                results.append({"ok": True, **upd})
        _dump({"ok": True, "checked": len(results), "results": results})
        return 0

    if args.cmd == "warc":
        from wsc.warc import replay_url

        _dump({"records": replay_url(args.path, target_url=args.url)})
        return 0

    if args.cmd == "modules":
        _dump(load_modules())
        return 0

    if args.cmd == "doctor":
        from wsc.desktop import find_cua_driver, probe_tailnet_peers
        from wsc.gpu import probe_vulkan

        _dump({
            "version": __version__,
            "modules": {k: v["state"] for k, v in load_modules().items()},
            "binaries": {
                "obscura": find_bin("obscura.exe", "obscura"),
                "pinchtab": find_bin("pinchtab.exe", "pinchtab"),
                "openserp": find_bin("openserp.exe", "openserp"),
                "cf": find_bin("cf.cmd", "cf.exe", "cf"),
                "ego_browser": find_bin("ego-browser.exe", "ego-browser", extra=(Path.home() / ".local/share/ego/active_version_dir/ego-browser.exe",)),
                "cua_driver": find_cua_driver(),
                "tach": find_bin("tach.exe", "tach"),
                "mcporter": find_bin("mcporter.cmd", "mcporter"),
                "opencli": find_bin("opencli.cmd", "opencli"),
                "defuddle": find_bin("defuddle.cmd", "defuddle"),
            },
            "gpu": probe_vulkan(),
            "tailnet_peers": probe_tailnet_peers(),
        })
        return 0

    if args.cmd == "audit":
        from wsc.audit import run_full_audit

        res = run_full_audit()
        _dump(res)
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
