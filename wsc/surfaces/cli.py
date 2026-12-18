"""L5 Unified CLI for WebSearchCrawl v4.3 (100% compatible with sibling callers: `wsc read <url>`, `crawl fetch --format markdown`, `agent-reach search <platform> <query>`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from wsc import __version__
from wsc.kernel.config import ensure_utf8_stdio, find_bin, safe_is_file
from wsc.kernel.registry import load_modules


def _dump(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _add_fetch_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("url")
    p.add_argument("--engine", default="auto")
    p.add_argument("--timeout", type=float, default=35.0)
    p.add_argument("--proxy", default=None)
    p.add_argument("--private", action="store_true")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--respect-robots", action="store_true", help="Check RFC 9309 robots.txt via Scrapy protego")
    p.add_argument("--gpu-clean", action="store_true", help="Use local RTX Vulkan GPU for noisy HTML cleaning fallback")
    p.add_argument("--shadow", action="store_true", help="Try cached $0 pure-HTTP Shadow API replay before HTML/browser")
    p.add_argument("--warc", default=None, help="Optional ISO 28500 .warc.gz output path")
    p.add_argument("--format", "-f", default="markdown", choices=("markdown", "md", "json", "html", "text"))
    p.add_argument("--json", action="store_true")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wsc", description=f"WebSearchCrawl v{__version__} — 6-layer OSS-first orchestrator")
    p.add_argument("--version", action="version", version=json.dumps({"version": __version__, "cli": "wsc-py"}))
    sub = p.add_subparsers(dest="cmd")

    _add_fetch_args(sub.add_parser("fetch", help="Fetch URL via auto|http|wreq|shadow|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox"))
    _add_fetch_args(sub.add_parser("read", help="Alias for `fetch` (WriteHub & agent-reach compatibility)"))

    pmap = sub.add_parser("map", help="Discover site URLs via Crawl4AI AsyncUrlSeeder + /llms.txt (0 browser)")
    pmap.add_argument("domain")
    pmap.add_argument("--source", default="sitemap+cc", choices=("sitemap", "cc", "sitemap+cc", "llms", "sitemap+cc+llms"))
    pmap.add_argument("--pattern", default="*")
    pmap.add_argument("--query", default="")
    pmap.add_argument("--max-urls", type=int, default=100)

    pllms = sub.add_parser("llms", help="Discover /llms.txt, /llms-full.txt, and same-origin doc shards over pure HTTP")
    pllms.add_argument("domain")
    pllms.add_argument("--max-shards", type=int, default=8)

    pbat = sub.add_parser("batch", help="Parallel RAM-bounded batch crawl via Crawl4AI MemoryAdaptiveDispatcher or Scrapling AsyncStealthySession")
    pbat.add_argument("urls", nargs="+")
    pbat.add_argument("--engine", default="crawl4ai", choices=("crawl4ai", "scrapling"))
    pbat.add_argument("--query", default="")
    pbat.add_argument("--concurrency", type=int, default=4)
    pbat.add_argument("--ingest", action="store_true")

    papi = sub.add_parser("apis", help="Discover or replay Shadow XHR/JSON APIs")
    papi.add_argument("url")
    papi.add_argument("--replay", action="store_true", help="Replay previously discovered GET JSON API over pure HTTP")

    ps = sub.add_parser("site", help="Deep crawl a site via Crawl4AI (BFS / Best-First)")
    ps.add_argument("url")
    ps.add_argument("--depth", type=int, default=2)
    ps.add_argument("--max-pages", type=int, default=20)
    ps.add_argument("--query", default="")
    ps.add_argument("--ingest", action="store_true")

    pq = sub.add_parser("search", help="Federated 59-platform OSS + Tier-0 search (supports `search <query>` or `search <platform> <query>`)")
    pq.add_argument("terms", nargs="+")
    pq.add_argument("--platform", default="")
    pq.add_argument("--limit", type=int, default=10)
    pq.add_argument("--no-cache", action="store_true")

    pr = sub.add_parser("research", help="Research a question and return traceable evidence (schema_version=2)")
    pr.add_argument("query")
    pr.add_argument("--find", help="Locate words in a pinned arXiv PDF or one exact public .pdf --source (optional #page=N)")
    pr.add_argument("--column", choices=("full", "left", "right"), default="full")
    pr.add_argument("--limit", type=int, default=6)
    pr.add_argument("--rounds", type=int, default=2)
    pr.add_argument("--max-fetch", type=int, help="First-round source read limit, including paper lookups. "
                    "Later rounds have separate allowances. Zero disables source reads.")
    pr.add_argument("--max-reads", type=int, help="Hard source read limit across all rounds, including failed reads (v2)")
    pr.add_argument("--need", action="append", dest="needs", help="Check up to 8 phrases against the text read (repeat). Does not assert meaning or change the search query.")
    pr.add_argument("--angle", action="append", dest="angles", help="Append a public phrase to a later web search. Up to two. Shares the same read and round limits.")
    pr.add_argument("--purpose", choices=("locate", "compare", "investigate", "counterexample", "transfer", "discover"))
    pr.add_argument("--cognition", choices=("auto", "local", "off"), default="auto",
                    help="Use explicitly configured adapters, local only, or no model proposals")
    pr.add_argument("--schema-version", type=int, default=2)
    pr.add_argument("--target", default="", help="Named target to look up separately if a plain query misses it")
    pr.add_argument("--platform", choices=("web", "github"), default="web")
    pr.add_argument("--source", action="append", dest="sources", help="Read only these public URLs (repeat, max 8, subject to --limit). No redirects or search.")
    pr.add_argument("--brief", action="store_true", help="Read source passages, alternate titles and gaps (v2)")
    pr.add_argument("--track", metavar="new|REF", help="Save local evidence or compare against REF (v2)")
    pr.add_argument("--recall", metavar="REF", help="Read saved evidence offline with the same question and scope")
    pr.add_argument("--check-saved", action="append", metavar="TEXT",
                    help="Locate another phrase in saved text with --recall only (offline, repeat up to 8 times)")

    pd = sub.add_parser("doc", help="Convert PDF/Image/Office/Media via pdf_oxide / RTX GPU OCR / isolated Docling / markitdown / yt-dlp")
    pd.add_argument("target")
    pd.add_argument("--scan", action="store_true", help="Locate --find with local Windows OCR in a PDF or PNG/JPEG (up to 8 pages or --page)")
    pd.add_argument("--find", help="Find a case-sensitive phrase in a PDF, scan or captions")
    pd.add_argument("--captions", action="store_true", help="Locate --find in UTF-8 VTT/SRT or public HTML media tracks (no audio verification)")
    pd.add_argument("--track", type=int, help="Select a listed HTML caption track (1-based)")
    pd.add_argument("--page", type=int, help="Limit --find to this PDF page (1-based)")
    pd.add_argument("--column", choices=("full", "left", "right"), default="full", help="Search full width or a page half")
    pd.add_argument("--deep", action="store_true", help="Use isolated IBM Docling venv")
    pd.add_argument("--ocr", action="store_true", help="Force local RTX GPU OCR (LightOnOCR-3 / Qwen3-VL)")

    pe = sub.add_parser("extract", help="Extract CSS fields (flat or row-scoped) and/or HTML tables via Scrapling & Lexbor")
    pe.add_argument("url")
    pe.add_argument("--css", default="", help='JSON dict of {"field": "selector"}')
    pe.add_argument("--base-selector", default="", help="Optional repeating row container CSS selector for aligned records")
    pe.add_argument("--tables", action="store_true", help="Extract structured HTML tables and GFM Markdown")
    pe.add_argument("--adaptive", action="store_true")

    pm = sub.add_parser("memory", help="LanceDB native hybrid + BTree + RTX 5070 Ti Qwen3 memory")
    pm.add_argument("action", choices=("search", "ingest", "stats", "optimize"))
    pm.add_argument("arg", nargs="?")
    pm.add_argument("--url", default="")
    pm.add_argument("--title", default="")
    pm.add_argument("--prefix", default="")
    pm.add_argument("--limit", type=int, default=8)

    pt = sub.add_parser("tree", help="PageIndex hierarchical TOC tree query over a long Markdown/PDF file")
    pt.add_argument("file")
    pt.add_argument("query")
    pt.add_argument("--top-k", type=int, default=3)
    pt.add_argument("--gpu", action="store_true")

    pg = sub.add_parser("graph", help="Embedded bi-temporal knowledge graph (`add`|`query`)")
    pg.add_argument("action", choices=("add", "query"))
    pg.add_argument("--subject", default="")
    pg.add_argument("--predicate", default="")
    pg.add_argument("--object", default="")
    pg.add_argument("--url", default="")
    pg.add_argument("--history", action="store_true")

    pv = sub.add_parser("vision", help="CuaDriver live UIA + local RTX 5070 Ti Qwen3-VL click target resolver")
    pv.add_argument("image")
    pv.add_argument("target")
    pv.add_argument("--app", default="")
    pv.add_argument("--pid", type=int, default=None)
    pv.add_argument("--width", type=int, default=1920)
    pv.add_argument("--height", type=int, default=1080)

    pwt = sub.add_parser("watch", help="Zero-token URL change monitor (ETag/304 + single-truth archive SHA-256 diff)")
    pwt.add_argument("action", choices=("add", "list", "check"))
    pwt.add_argument("url", nargs="?")
    pwt.add_argument("--label", default="")

    pw = sub.add_parser("warc", help="ISO 28500 WARC replay and offline golden-contract verification via official warcio")
    pw.add_argument("path")
    pw.add_argument("--url", default=None)
    pw.add_argument("--contract", action="store_true", help="Run offline golden-fixture contract verification")
    pw.add_argument("--expect-status", type=int, default=200)
    pw.add_argument("--require", action="append", default=[], help="Required substring in response body (repeatable)")
    pw.add_argument("--forbid", action="append", default=[], help="Forbidden substring in response body (repeatable)")
    pw.add_argument("--min-chars", type=int, default=1)

    pdmn = sub.add_parser("daemon", help="Manage warm loopback daemon for sub-50ms hot Go CLI execution (120s idle auto-exit)")
    pdmn.add_argument("action", choices=("start", "stop", "status", "serve"))
    pdmn.add_argument("--idle-sec", type=float, default=120.0)
    pdmn.add_argument("--port", type=int, default=0)
    pdmn.add_argument("--state-file", default="")

    sub.add_parser("platforms", help="List all 59 declarative platforms and aliases")
    sub.add_parser("modules", help="List declarative OSS modules, UsedBy blast radius, and 4-state contracts")
    sub.add_parser("doctor", help="Inspect installed OSS binaries, Vulkan RTX GPU, models, CuaDriver, Tailnet")
    sub.add_parser("audit", help="Run official Rust `tach check` + SPDX License Firewall + provenance.json + contract/tombstone gate")
    sub.add_parser("canary", help="Run live 3-bucket canary drift triage (NETWORK_OR_WAF | SELECTOR_DOM | SCHEMA_CONTRACT)")
    sub.add_parser("bench", help="Run honest reproducible local micro-benchmarks with SHA-256 receipt")
    return p


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0

    if args.cmd in {"fetch", "read"}:
        from wsc.fetch.router import fetch

        fmt = "json" if args.json else args.format
        page = fetch(
            args.url,
            engine=args.engine,
            timeout=args.timeout,
            proxy=args.proxy,
            private=args.private,
            use_cache=not args.no_cache,
            respect_robots=args.respect_robots,
            record_warc=Path(args.warc) if args.warc else None,
            use_gpu_clean=args.gpu_clean,
            use_shadow_api=args.shadow,
            prefer_html=(fmt == "html"),
        )
        if fmt == "json":
            _dump(page.to_dict())
            return 0 if page.ok() else 1
        if fmt == "html":
            if not page.ok():
                print(f"ERROR ({page.engine}): {page.error}")
                return 1
            if not (page.html or "").strip():
                print(f"ERROR ({page.engine}): html_unavailable: response did not return HTML")
                return 1
            print(page.html)
            return 0
        print(page.markdown if page.ok() else f"ERROR ({page.engine}): {page.error}")
        return 0 if page.ok() else 1

    if args.cmd == "map":
        from wsc.fetch.browsers_crawl import map_site

        res = map_site(args.domain, source=args.source, pattern=args.pattern, query=args.query, max_urls=args.max_urls)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "llms":
        from wsc.fetch.http import discover_llms_txt

        res = discover_llms_txt(args.domain, max_shards=args.max_shards)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "batch":
        from wsc.store.pipeline import crawl_batch

        res = crawl_batch(args.urls, engine=args.engine, query=args.query, max_concurrency=args.concurrency, ingest_memory=args.ingest)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "apis":
        from wsc.fetch.shadow_api import compile_har_routes, discover_shadow_apis, replay_shadow_api

        if not args.replay and safe_is_file(args.url) and str(args.url).lower().endswith(".har"):
            routes = compile_har_routes(args.url, save=True)
            res = {"ok": True, "engine": "shadow_api:har_compiler", "har_file": str(args.url), "count": len(routes), "apis": routes}
        else:
            res = replay_shadow_api(args.url) if args.replay else discover_shadow_apis(args.url)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "site":
        from wsc.store.pipeline import crawl_site

        res = crawl_site(args.url, max_depth=args.depth, max_pages=args.max_pages, query=args.query, ingest_memory=args.ingest)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "search":
        from wsc.search.catalog import PLATFORM_ALIASES, PLATFORM_CATALOG
        from wsc.search.deep_research import federated_search

        plat = (args.platform or "").strip().lower()
        terms = list(args.terms)
        if not plat and len(terms) >= 2 and (terms[0].lower() in PLATFORM_CATALOG or terms[0].lower() in PLATFORM_ALIASES):
            plat = terms[0].lower()
            query_str = " ".join(terms[1:])
        else:
            plat = plat or "web"
            query_str = " ".join(terms)
        res = federated_search(query_str, platform=plat, limit=args.limit, cache_ttl=0.0 if args.no_cache else 120.0)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "research":
        from wsc.search.brief import render_brief
        from wsc.surfaces.research import cli_cognition, research_result

        if args.brief and args.schema_version <= 1:
            print("--brief requires schema version 2")
            return 2
        res = research_result(args.query, find=args.find, column=args.column,
                            limit=args.limit, rounds=args.rounds, max_fetch=args.max_fetch, schema_version=args.schema_version,
                            target=args.target, platform=args.platform, sources=args.sources,
                            track=args.track, recall=args.recall, check_saved=args.check_saved, purpose=args.purpose,
                            needs=args.needs, angles=args.angles, max_reads=args.max_reads, cognition=cli_cognition(args.cognition))
        if args.brief:
            print(render_brief(res))
        else:
            _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "doc":
        from wsc.store.docs_media import read_document

        res = read_document(args.target, captions=args.captions, track=args.track, deep=args.deep,
                            ocr=args.ocr, find=args.find, page=args.page, column=args.column, scan=args.scan)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "extract":
        from wsc.fetch.distill import extract_css, extract_tables
        from wsc.fetch.router import fetch

        if not args.css and not args.tables:
            _dump({"ok": False, "error": "provide --css JSON and/or --tables"})
            return 2
        page = fetch(args.url, prefer_html=True)
        if not page.ok():
            _dump({"ok": False, "error": page.error})
            return 1
        if not (page.html or "").strip():
            _dump({"ok": False, "url": page.url, "error": "html_unavailable: response did not contain HTML for DOM extraction"})
            return 1
        out: dict[str, Any] = {"ok": True, "url": page.url}
        if args.css:
            try:
                sel_obj = json.loads(args.css)
            except ValueError as exc:
                _dump({"ok": False, "error": f"invalid --css JSON: {exc}"})
                return 2
            if not isinstance(sel_obj, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in sel_obj.items()):
                _dump({"ok": False, "error": '--css must be a JSON object mapping {"field": "selector"}'})
                return 2
            out["fields"] = extract_css(
                page.html,
                selectors=sel_obj,
                url=page.url,
                adaptive=args.adaptive,
                base_selector=args.base_selector,
            )
        if args.tables:
            out["tables"] = extract_tables(page.html)
        _dump(out)
        return 0

    if args.cmd == "memory":
        from wsc.store.memory import MemoryStore

        ms = MemoryStore()
        if args.action == "stats":
            res = ms.stats()
            _dump(res)
            return 0 if res.get("ok", True) else 1
        if args.action == "optimize":
            res = ms.optimize()
            _dump(res)
            return 0 if res.get("ok", True) else 1
        if args.action == "search":
            res = ms.search(args.arg or "", limit=args.limit, url_prefix=args.prefix)
            _dump(res)
            return 0 if res.get("ok", True) else 1
        text = Path(args.arg).read_text(encoding="utf-8", errors="replace") if safe_is_file(args.arg) else (args.arg or sys.stdin.read())
        res = ms.ingest(url=args.url or "local://manual", title=args.title, markdown=text)
        _dump(res)
        return 0 if res.get("ok", True) else 1

    if args.cmd == "tree":
        from wsc.store.docs_media import convert_document
        from wsc.store.tree_index import query_toc_tree

        p = Path(args.file)
        if not safe_is_file(p):
            _dump({"ok": False, "error": f"file not found: {p}"})
            return 1
        if p.suffix.lower() == ".pdf":
            conv = convert_document(p)
            if not conv.get("ok") or not (conv.get("markdown") or "").strip():
                _dump({"ok": False, "error": str(conv.get("error") or "pdf_conversion_failed"), "file": str(p)})
                return 1
            md = str(conv.get("markdown") or "")
        else:
            md = p.read_text(encoding="utf-8", errors="replace")
        res = query_toc_tree(md, args.query, top_k=args.top_k, use_gpu_reasoner=args.gpu)
        _dump(res)
        return 0 if res.get("ok", True) else 1

    if args.cmd == "graph":
        from wsc.store.temporal_graph import TemporalGraph

        tg = TemporalGraph()
        if args.action == "add":
            res = tg.add_fact(args.subject, args.predicate, args.object, source_url=args.url)
            _dump(res)
            return 0 if res.get("ok", True) else 1
        _dump({"ok": True, "facts": tg.query(subject=args.subject, predicate=args.predicate, include_history=args.history)})
        return 0

    if args.cmd == "vision":
        from wsc.desktop.cua_vision import resolve_click_target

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
        from wsc.surfaces.watch import run_watch

        res = run_watch(args.action, args.url, args.label)
        _dump(res)
        if res.get("ok"):
            return 0
        return 2 if args.action == "add" else 1

    if args.cmd == "warc":
        if args.contract:
            from wsc.governance.contracts import run_warc_contract

            res = run_warc_contract(
                args.path,
                target_url=args.url,
                expected_status=args.expect_status,
                require_substrings=args.require,
                forbid_substrings=args.forbid,
                min_chars=args.min_chars,
            )
            _dump(res)
            return 0 if res.get("ok") else 1
        from wsc.kernel.archive import replay_url

        if not safe_is_file(args.path):
            _dump({"ok": False, "error": f"warc file not found: {args.path}", "records": []})
            return 1
        recs = replay_url(args.path, target_url=args.url)
        _dump({"ok": True, "records": recs})
        return 0

    if args.cmd == "daemon":
        from wsc.surfaces.daemon import daemon_status, serve_daemon, start_daemon_bg, stop_daemon

        sfile = Path(args.state_file) if args.state_file else None
        if args.action == "serve":
            return serve_daemon(port=args.port, idle_sec=args.idle_sec, state_file=sfile)
        if args.action == "start":
            res = start_daemon_bg(idle_sec=args.idle_sec, port=args.port, state_file=sfile)
        elif args.action == "stop":
            res = stop_daemon(state_file=sfile)
        else:
            res = daemon_status(state_file=sfile)
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "platforms":
        from wsc.search.catalog import list_all_platforms

        _dump(list_all_platforms())
        return 0

    if args.cmd == "modules":
        _dump(load_modules())
        return 0

    if args.cmd == "doctor":
        from wsc.desktop.cua_vision import find_cua_driver
        from wsc.gpu import probe_vulkan
        from wsc.kernel.tailnet import probe_tailnet_peers

        _dump({
            "version": __version__,
            "modules": {k: {"state": v["state"], "used_by": v.get("used_by", [])} for k, v in load_modules().items()},
            "binaries": {
                "obscura": find_bin("obscura.exe", "obscura"),
                "pinchtab": find_bin("pinchtab.exe", "pinchtab"),
                "openserp": find_bin("openserp.exe", "openserp"),
                "cf": find_bin("cf.exe", "cf"),
                "ego_browser": find_bin("ego-browser.exe", "ego-browser", extra=(Path.home() / ".local/share/ego/active_version_dir/ego-browser.exe",)),
                "cua_driver": find_cua_driver(),
                "tach": find_bin("tach.exe", "tach"),
                "gh": find_bin("gh.exe", "gh"),
                "yt_dlp": find_bin("yt-dlp.exe", "yt-dlp"),
            },
            "gpu": probe_vulkan(),
            "tailnet_peers": probe_tailnet_peers(),
        })
        return 0

    if args.cmd == "audit":
        from wsc.governance.audit import run_full_audit

        res = run_full_audit()
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "canary":
        from wsc.surfaces.canary import run_canary

        res = run_canary()
        _dump(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "bench":
        from wsc.surfaces.bench import run_honest_bench

        res = run_honest_bench()
        _dump(res)
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
