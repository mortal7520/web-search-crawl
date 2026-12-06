#!/usr/bin/env python3
"""crawl-kit MCP server (stdio, compatible with mcp 2.3.0 MCPServer).

Exposes 10 async-safe bounded tools:
  crawl_fetch             one URL -> markdown/text/html (auto escalation)
  crawl_batch             many URLs -> files on disk + summary
  crawl_site              site crawl with SQLite frontier & resume
  crawl_map               sitemap.xml + robots + link graph
  crawl_extract           CSS selector table / JSON-LD
  crawl_doc               pdf/docx/xlsx/pptx/html -> markdown (anymd/markitdown)
  crawl_media             yt-dlp metadata / captions
  crawl_search_and_fetch  agent-reach search + optional top-N Markdown crawl
  crawl_browser_audit     Layer 3 browser fingerprint/TLS audit
  crawl_doctor            engine health matrix
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_HERE_NORM = os.path.normcase(os.path.abspath(os.path.dirname(__file__)))
_ROOT_STR = str(ROOT)
sys.path[:] = [_ROOT_STR] + [
    p for p in sys.path
    if os.path.normcase(os.path.abspath(p or ".")) != _HERE_NORM and p != _ROOT_STR
]

from core.env import WORK_DIR, ensure_utf8_stdio  # noqa: E402
from core.envelope import DEFAULT_MAX_CHARS, cap_text, dumps_json, err_envelope  # noqa: E402
from core.net_guard import (  # noqa: E402
    NetGuardError,
    install_playwright_route_guard,
    scrub_credentials,
    validate_public_url,
)
from mcp.server.mcpserver import MCPServer  # noqa: E402

ensure_utf8_stdio()
mcp = MCPServer("crawl-kit")

_CRAWL_MOD = None
_CRAWL_LOCK = threading.Lock()
_IDLE_LOCK = threading.Lock()
_IDLE_TIMER: threading.Timer | None = None
_LAST_ACTIVITY = time.monotonic()


def _get_crawl():
    """Lazy-load crawl.crawl on first tool call to keep idle MCP startup footprint minimal."""
    global _CRAWL_MOD
    if _CRAWL_MOD is None:
        with _CRAWL_LOCK:
            if _CRAWL_MOD is None:
                from crawl import crawl as _crawl_mod
                _CRAWL_MOD = _crawl_mod
    return _CRAWL_MOD


def _trim_process_memory() -> None:
    """Reclaim idle browsers, SQLite caches, Python cycles, and Windows working set."""
    with contextlib.suppress(Exception):
        if "wsc.capsules.async_browser_pool" in sys.modules:
            sys.modules["wsc.capsules.async_browser_pool"].close_browser_pool()
    with contextlib.suppress(Exception):
        if "crawl.engines.ego_lite_engine" in sys.modules:
            sys.modules["crawl.engines.ego_lite_engine"].close_worker()
    with contextlib.suppress(Exception):
        if "core.sqlite_util" in sys.modules:
            sys.modules["core.sqlite_util"].close_all()
    gc.collect()
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import ctypes
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetProcessWorkingSetSize(handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1))


def _touch_activity() -> None:
    global _IDLE_TIMER, _LAST_ACTIVITY
    _LAST_ACTIVITY = time.monotonic()
    idle_sec = float(os.environ.get("WSC_MCP_IDLE_RECLAIM_SEC", "180") or "180")
    if idle_sec <= 0:
        return
    with _IDLE_LOCK:
        if _IDLE_TIMER is not None:
            _IDLE_TIMER.cancel()
        t = threading.Timer(idle_sec, _idle_reclaim_callback, args=(idle_sec,))
        t.daemon = True
        t.start()
        _IDLE_TIMER = t


def _idle_reclaim_callback(idle_sec: float) -> None:
    if (time.monotonic() - _LAST_ACTIVITY) >= idle_sec * 0.9:
        _trim_process_memory()


def _spool_markdown(url: str, body: str) -> str:
    spool_dir = Path(os.environ.get("WSC_OUT_ROOT", str(WORK_DIR))).resolve() / "_mcp_spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{url}|{len(body)}".encode("utf-8", "ignore")).hexdigest()[:12]
    target = spool_dir / f"fetch_{digest}.md"
    target.write_text(body, encoding="utf-8", errors="replace")
    return str(target)

_ALLOWED_DOC_EXTS = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx", ".html", ".htm", ".md", ".txt", ".csv", ".rtf", ".epub",
})
_ALLOWED_AUDIT_ENGINES = frozenset({
    "best", "fingerprint-chromium", "cloakbrowser", "patchright", "camoufox", "tls",
})


def _safe_out_dir(raw: str) -> Path:
    root = Path(os.environ.get("WSC_OUT_ROOT", str(WORK_DIR))).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = Path(raw).expanduser()
    resolved = target.resolve() if target.is_absolute() else (root / target).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"out_dir must stay under {root}")
    return resolved


def _scrub_home(text: object) -> str:
    s = scrub_credentials(text)
    home = str(Path.home())
    if home:
        for variant in (home, home.replace("\\", "/")):
            s = re.sub(re.escape(variant), "~", s, flags=re.IGNORECASE)
    return s


def _err(exc: Exception) -> str:
    return dumps_json(err_envelope(_scrub_home(f"{type(exc).__name__}: {exc}")))


def _timeout_err(seconds: float) -> str:
    return dumps_json(err_envelope(f"Tool execution timed out after {int(seconds)}s", state="timeout"))


@mcp.tool()
async def crawl_fetch(
    url: str,
    engine: str = "auto",
    wait: float | None = None,
    stealth: bool = False,
    cookie: str | None = None,
    headers: dict[str, str] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    query: str | None = None,
    use_cache: bool = True,
    save_to_file: bool = False,
) -> str:
    """Fetch one public URL and return clean Markdown + structured metadata (or file path if save_to_file=True)."""
    _touch_activity()
    try:
        crawl_mod = _get_crawl()
        if engine not in crawl_mod.SUPPORTED_ENGINES:
            return dumps_json(err_envelope(f"Unsupported engine '{engine}'", state="rejected"))
        p = await asyncio.wait_for(
            asyncio.to_thread(
                crawl_mod.fetch,
                url,
                engine=engine,
                wait=wait,
                stealth=stealth,
                cookies=cookie,
                headers=headers,
                query=query,
                use_cache=use_cache,
            ),
            timeout=120.0,
        )
        challenged = crawl_mod.looks_challenged(p.status, p.html, p.text)
        full_body = p.markdown or p.text or ""
        capped = max(1, min(int(max_chars), 200000))
        body, trunc = cap_text(full_body, capped)
        env = {
            **p.brief(),
            "ok": p.ok() and not challenged,
            "challenged": challenged,
            "truncated": trunc,
            "fallback_chain": p.meta.get("fallback_chain", []),
        }
        if save_to_file or (trunc and len(full_body) > capped):
            spool_path = _spool_markdown(p.url or url, full_body)
            env["spool_file"] = spool_path
            env["total_chars"] = len(full_body)
            if save_to_file:
                preview, _ = cap_text(full_body, min(1200, capped))
                return dumps_json(env) + "\n\n" + preview
        return dumps_json(env) + "\n\n" + body
    except asyncio.TimeoutError:
        return _timeout_err(120.0)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_batch(
    urls: list[str],
    out_dir: str,
    engine: str = "auto",
    concurrency: int = 4,
    rate: float = 0.0,
    resume: bool = True,
    ignore_robots: bool = False,
    cookie: str | None = None,
) -> str:
    """Fetch multiple URLs concurrently into out_dir with SQLite frontier resume."""
    try:
        safe_out = _safe_out_dir(out_dir)
        ns = argparse.Namespace(
            urls=urls,
            file=None,
            out=str(safe_out),
            engine=engine,
            concurrency=max(1, min(int(concurrency), 12)),
            rate=max(0.0, float(rate)),
            resume=resume,
            ignore_robots=ignore_robots,
            timeout=60,
            wait=None,
            proxy=None,
            stealth=False,
            cookie=cookie,
            header=None,
            private=False,
            quiet=True,
        )
        _touch_activity()
        crawl_mod = _get_crawl()
        buf = io.StringIO()
        code = await asyncio.wait_for(asyncio.to_thread(lambda: (_run_capture(crawl_mod.cmd_batch, ns, buf))), timeout=300.0)
        return buf.getvalue() or dumps_json({"ok": code == 0})
    except asyncio.TimeoutError:
        return _timeout_err(300.0)
    except ValueError as exc:
        return dumps_json(err_envelope(_scrub_home(str(exc)), state="rejected"))
    except Exception as exc:
        return _err(exc)


_STDOUT_LOCK = threading.Lock()


def _run_capture(fn, ns, buf: io.StringIO) -> int:
    with _STDOUT_LOCK, contextlib.redirect_stdout(buf):
        return int(fn(ns) or 0)


@mcp.tool()
async def crawl_site(
    seed: str,
    out_dir: str,
    depth: int = 1,
    max_pages: int = 30,
    engine: str = "auto",
    concurrency: int = 3,
    rate: float = 0.5,
    include: str | None = None,
    exclude: str | None = None,
    resume: bool = True,
    fresh: bool = False,
    ignore_robots: bool = False,
    cookie: str | None = None,
    query: str | None = None,
) -> str:
    """Crawl a site starting from seed with SQLite frontier (defaults to safe resume)."""
    try:
        safe_out = _safe_out_dir(out_dir)
        ns = argparse.Namespace(
            seed=seed,
            out=str(safe_out),
            depth=max(0, min(int(depth), 4)),
            max_pages=max(1, min(int(max_pages), 200)),
            engine=engine,
            concurrency=max(1, min(int(concurrency), 8)),
            rate=max(0.0, float(rate)),
            same_domain=True,
            include=include,
            exclude=exclude,
            resume=bool(resume and not fresh),
            fresh=bool(fresh),
            ignore_robots=ignore_robots,
            timeout=60,
            wait=None,
            proxy=None,
            stealth=False,
            cookie=cookie,
            header=None,
            private=False,
            quiet=True,
            query=query,
        )
        _touch_activity()
        crawl_mod = _get_crawl()
        buf = io.StringIO()
        code = await asyncio.wait_for(asyncio.to_thread(_run_capture, crawl_mod.cmd_crawl, ns, buf), timeout=300.0)
        return buf.getvalue() or dumps_json({"ok": code == 0})
    except asyncio.TimeoutError:
        return _timeout_err(300.0)
    except ValueError as exc:
        return dumps_json(err_envelope(_scrub_home(str(exc)), state="rejected"))
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_map(url: str, max_urls: int = 200, same_domain: bool = True) -> str:
    """Discover site URLs from robots.txt Sitemap, sitemap.xml, and link graph."""
    try:
        ns = argparse.Namespace(
            url=url,
            max_urls=max(1, min(int(max_urls), 1000)),
            same_domain=same_domain,
            exclude=None,
            out=None,
            engine="auto",
            timeout=60,
            wait=None,
            proxy=None,
            stealth=False,
            private=False,
        )
        _touch_activity()
        crawl_mod = _get_crawl()
        buf = io.StringIO()
        await asyncio.wait_for(asyncio.to_thread(_run_capture, crawl_mod.cmd_map, ns, buf), timeout=300.0)
        raw = buf.getvalue()
        try:
            return dumps_json(json.loads(raw), max_chars=50000)
        except ValueError:
            return dumps_json({"ok": False, "raw": raw[:2000]})
    except asyncio.TimeoutError:
        return _timeout_err(300.0)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_extract(
    url: str,
    css: str | None = None,
    jsonld: bool = False,
    engine: str = "auto",
    wait: float | None = None,
) -> str:
    """Extract structured CSS selector tables (`title=h1; link=a@href`) or JSON-LD."""
    _touch_activity()
    try:
        crawl_mod = _get_crawl()
        p = await asyncio.wait_for(asyncio.to_thread(crawl_mod.fetch, url, engine=engine, fmt="html", wait=wait), timeout=120.0)
        if not p.ok():
            return dumps_json(err_envelope(p.error or "fetch failed", url=url))
        out: dict = {"ok": True, "url": p.url, "engine": p.engine, "title": p.title}
        if css:
            out["rows"] = crawl_mod.extract_css(p.html or "", crawl_mod.parse_css_spec(css), p.url)[:200]
        if jsonld:
            out["jsonld"] = crawl_mod.extract_jsonld(p.html or "")[:10]
        if not css and not jsonld:
            out["markdown"], _ = cap_text(p.markdown)
        return dumps_json(out, max_chars=60000)
    except asyncio.TimeoutError:
        return _timeout_err(120.0)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_doc(
    src: str,
    backend: str = "auto",
    max_chars: int = DEFAULT_MAX_CHARS,
    doc_deep: bool = False,
) -> str:
    """Convert public URL or WSC_DOC_ROOT-contained document (pdf/docx/xlsx/pptx/html/md) to Markdown."""
    try:
        raw_src = str(src or "").strip()
        if raw_src.lower().startswith(("http://", "https://")):
            validate_public_url(raw_src, allow_private=False)
        else:
            doc_root = Path(os.environ.get("WSC_DOC_ROOT", str(WORK_DIR))).resolve()
            doc_root.mkdir(parents=True, exist_ok=True)
            cand = Path(raw_src).expanduser()
            resolved = cand.resolve() if cand.is_absolute() else (doc_root / cand).resolve()
            if not resolved.is_relative_to(doc_root):
                return dumps_json(err_envelope(f"Local document path must reside inside {doc_root}", state="rejected"))
            if resolved.suffix.lower() not in _ALLOWED_DOC_EXTS:
                return dumps_json(err_envelope(f"Disallowed document extension '{resolved.suffix}'", state="rejected"))
            raw_src = str(resolved)

        _touch_activity()
        crawl_mod = _get_crawl()
        capped = max(1, min(int(max_chars), 200000))
        ns = argparse.Namespace(src=raw_src, out=None, timeout=120, backend=backend, doc_deep=doc_deep, private=False, quiet=True)
        buf = io.StringIO()
        code = await asyncio.wait_for(asyncio.to_thread(_run_capture, crawl_mod.cmd_doc, ns, buf), timeout=300.0)
        body, trunc = cap_text(buf.getvalue(), capped)
        return dumps_json({"ok": code == 0, "truncated": trunc, "src": src}, indent=None) + "\n\n" + body
    except asyncio.TimeoutError:
        return _timeout_err(300.0)
    except NetGuardError as exc:
        return dumps_json(err_envelope(_scrub_home(f"{exc.state}: {exc.reason}"), state=exc.state))
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_media(url: str, captions: bool = False, langs: str = "zh.*,en.*") -> str:
    """Extract video/audio metadata or download subtitles via yt-dlp."""
    _touch_activity()
    try:
        crawl_mod = _get_crawl()
        ns = argparse.Namespace(url=url, captions=captions, langs=langs, out=None, timeout=180)
        buf = io.StringIO()
        code = await asyncio.wait_for(asyncio.to_thread(_run_capture, crawl_mod.cmd_media, ns, buf), timeout=300.0)
        return dumps_json({"ok": code == 0, "out": buf.getvalue()[:20000]})
    except asyncio.TimeoutError:
        return _timeout_err(300.0)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_search_and_fetch(
    query: str,
    platform: str = "all",
    limit: int = 5,
    fetch_top: int = 3,
    engine: str = "auto",
) -> str:
    """Search via agent-reach (59 platforms or 'all' federated) and crawl top results to Markdown."""
    try:
        ns = argparse.Namespace(
            platform=platform,
            query=query,
            limit=max(1, min(int(limit), 20)),
            platforms=None,
            rerank=True,
            fetch_top=max(0, min(int(fetch_top), 5)),
            engine=engine,
            timeout=45,
            private=False,
        )
        _touch_activity()
        crawl_mod = _get_crawl()
        buf = io.StringIO()
        await asyncio.wait_for(asyncio.to_thread(_run_capture, crawl_mod.cmd_search, ns, buf), timeout=300.0)
        raw = buf.getvalue()
        try:
            return dumps_json(json.loads(raw), max_chars=60000)
        except ValueError:
            return dumps_json({"ok": False, "raw": raw[:2000]})
    except asyncio.TimeoutError:
        return _timeout_err(300.0)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_browser_audit(url: str = "https://example.com/", engine: str = "best") -> str:
    """Run Layer 3 anti-detect consistency check or TLS probe on a validated public URL (CDP disabled)."""
    try:
        if engine not in _ALLOWED_AUDIT_ENGINES:
            return dumps_json(err_envelope(f"Unsupported or disallowed MCP audit engine '{engine}'", state="rejected"))
        safe_url, _ = validate_public_url(url, allow_private=False)
        from browser.browser_layer import consistency_report, http_tls_probe, launch

        if engine == "tls":
            res = await asyncio.wait_for(asyncio.to_thread(http_tls_probe, safe_url), timeout=120.0)
            return dumps_json({"ok": bool(res.get("ok")), **res})

        def _audit():
            b = launch(engine, headless=True, profile=f"mcp-audit-{engine}", fresh=True)
            try:
                pg = b.new_page()
                try:
                    if not install_playwright_route_guard(pg, allow_private=False):
                        raise NetGuardError("Browser engine does not support pre-request route guard", state="rejected")
                    pg.goto(safe_url, wait_until="domcontentloaded", timeout=60000)
                    pg.wait_for_timeout(1500)
                    validate_public_url(str(pg.url or safe_url), allow_private=False)
                    return b.engine, consistency_report(pg)
                finally:
                    pg.close()
            finally:
                b.close()

        resolved_engine, rep = await asyncio.wait_for(asyncio.to_thread(_audit), timeout=120.0)
        return dumps_json({
            "ok": bool((rep.get("_verdict") or {}).get("ok")),
            "engine": engine,
            "resolved_engine": resolved_engine,
            **rep,
        })
    except asyncio.TimeoutError:
        return _timeout_err(120.0)
    except NetGuardError as exc:
        return dumps_json(err_envelope(_scrub_home(f"{exc.state}: {exc.reason}"), state=exc.state))
    except Exception as exc:
        return _err(exc)


@mcp.tool()
async def crawl_doctor() -> str:
    """Report health status for all crawler engines, anti-detect browsers, and helpers."""
    _touch_activity()
    try:
        crawl_mod = _get_crawl()
        buf = io.StringIO()
        await asyncio.wait_for(asyncio.to_thread(_run_capture, crawl_mod.cmd_doctor, None, buf), timeout=120.0)
        return buf.getvalue()
    except asyncio.TimeoutError:
        return _timeout_err(120.0)
    except Exception as exc:
        return _err(exc)


if __name__ == "__main__":
    try:
        mcp.run(transport="stdio")
    except Exception:
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
