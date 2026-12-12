"""L5 Official `mcp` v2 `MCPServer` for `crawl-kit` with process-level `fd=1` stdio isolation (prevents third-party library `print()` from ever corrupting JSON-RPC framing)."""

from __future__ import annotations

import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("web-search-crawl")

_SENSITIVE_FILENAMES = frozenset({
    ".env",
    "mcporter.json",
    ".credentials.json",
    "id_rsa",
    "id_ed25519",
    "daemon.json",
    "daemon.win.json",
    "daemon.posix.json",
})


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _check_mcp_local_path(raw_path: str) -> tuple[Path | None, str]:
    """Confine MCP local file reads/writes to explicit allowed roots and block secret/state directories."""
    from wsc.kernel.config import CONFIG_DIR, OUT_DIR, STATE_DIR

    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError as exc:
        return None, f"invalid_path: {exc}"

    home = Path.home()
    denied_dirs = [CONFIG_DIR, STATE_DIR, home / ".ssh", home / ".agent-reach", home / ".claude"]
    if resolved.name.lower() in _SENSITIVE_FILENAMES:
        return None, f"blocked_path: sensitive file '{resolved.name}' is not accessible via MCP"
    for d in denied_dirs:
        try:
            dr = d.expanduser().resolve()
            if resolved == dr or resolved.is_relative_to(dr):
                return None, "blocked_path: sensitive directory is not accessible via MCP"
        except OSError:
            continue

    raw_roots = os.environ.get("WSC_DOC_ROOTS", "").strip()
    roots = [Path(r) for r in raw_roots.split(os.pathsep) if r.strip()] if raw_roots else [Path.cwd(), OUT_DIR, Path(tempfile.gettempdir())]
    for root in roots:
        try:
            rr = root.expanduser().resolve()
            if resolved == rr or resolved.is_relative_to(rr):
                return resolved, ""
        except OSError:
            continue
    return None, "blocked_path: path outside allowed MCP roots (set WSC_DOC_ROOTS to extend)"


def _spill_large_result(prefix: str, payload: dict[str, Any], *, max_chars: int = 24_000, text_field: str = "markdown") -> str:
    """Protect LLM context windows by scrubbing & spilling oversized payloads cleanly to `OUT_DIR` with a strictly bounded summary."""
    from wsc.kernel.net_guard import scrub_credentials

    raw = scrub_credentials(_j(payload))
    if max_chars <= 0 or len(raw) <= max_chars:
        return raw
    from wsc.kernel.config import OUT_DIR

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = OUT_DIR / f"{prefix}_{int(time.time())}_{secrets.token_hex(4)}.json"
    out_file.write_text(raw, encoding="utf-8")
    text_val = scrub_credentials(str(payload.get(text_field) or ""))
    preview_key = f"{text_field}_preview"
    compact: dict[str, Any] = {
        "spilled": True,
        "output_file": str(out_file),
        "total_chars": len(raw),
        f"{text_field}_chars": len(text_val),
    }
    for k in ("ok", "status", "engine", "url", "path", "title", "error"):
        if k in payload and payload[k] not in (None, ""):
            v = payload[k]
            compact[k] = scrub_credentials(str(v))[:160] if isinstance(v, str) else v
    compact[preview_key] = ""
    base_len = len(_j(compact))
    budget = max(0, min(4000, max_chars - base_len - 16))
    if budget > 0 and text_val:
        compact[preview_key] = text_val[:budget]
    out_str = scrub_credentials(_j(compact))
    if len(out_str) > max_chars:
        compact.pop("title", None)
        compact.pop("error", None)
        compact[preview_key] = ""
        out_str = scrub_credentials(_j(compact))
    if len(out_str) > max_chars:
        minimal = {"spilled": True, "output_file": str(out_file), "total_chars": len(raw)}
        out_str = json.dumps(minimal, ensure_ascii=False)
    return out_str


@mcp.tool()
def crawl_fetch(
    url: str,
    engine: str = "auto",
    timeout: float = 35.0,
    use_cache: bool = True,
    respect_robots: bool = False,
    warc: str = "",
    gpu_clean: bool = False,
    proxy: str = "",
    max_chars: int = 24000,
) -> str:
    """Fetch a public URL to Markdown via auto|http|wreq|shadow|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox (spills >max_chars to OUT_DIR)."""
    from wsc.fetch.router import fetch

    warc_path: Path | None = None
    if warc:
        warc_path, err = _check_mcp_local_path(warc)
        if err:
            return _j({"ok": False, "error": err})
    data = fetch(
        url,
        engine=engine,
        timeout=timeout,
        proxy=proxy or None,
        use_cache=use_cache,
        respect_robots=respect_robots,
        record_warc=warc_path,
        use_gpu_clean=gpu_clean,
    ).to_dict()
    return _spill_large_result("crawl_fetch", data, max_chars=max_chars)


@mcp.tool()
def crawl_site(url: str, max_depth: int = 2, max_pages: int = 15, query: str = "", ingest_memory: bool = False) -> str:
    """Deep-crawl a site via official Crawl4AI BFS / Best-First strategies (spills large results with collision-free filename)."""
    from wsc.kernel.config import OUT_DIR
    from wsc.store.pipeline import crawl_site as _crawl_site

    res = _crawl_site(url, max_depth=max_depth, max_pages=max_pages, query=query, ingest_memory=ingest_memory)
    raw = _j(res)
    if len(raw) > 24_000 and res.get("pages"):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out_file = OUT_DIR / f"crawl_site_{int(time.time())}_{secrets.token_hex(4)}.json"
        out_file.write_text(raw, encoding="utf-8")
        compact = {
            **{k: v for k, v in res.items() if k != "pages"},
            "output_file": str(out_file),
            "pages": [
                {"url": p.get("url"), "status": p.get("status"), "title": p.get("title"), "chars": len(p.get("markdown") or "")}
                for p in res["pages"]
            ],
        }
        return _j(compact)
    return raw


@mcp.tool()
def crawl_doc(target: str, deep: bool = False, ocr: bool = False, max_chars: int = 24000) -> str:
    """Convert PDF/Image/Office via Rust pdf_oxide / RTX GPU OCR / isolated IBM Docling / markitdown, or video metadata via yt-dlp."""
    from wsc.store.docs_media import convert_document, fetch_media_meta

    if target.startswith(("http://", "https://")):
        return _spill_large_result("crawl_media", fetch_media_meta(target), max_chars=max_chars, text_field="description")
    safe_path, err = _check_mcp_local_path(target)
    if err or safe_path is None:
        return _j({"ok": False, "error": err or "blocked_path"})
    return _spill_large_result("crawl_doc", convert_document(safe_path, deep=deep, ocr=ocr), max_chars=max_chars)


@mcp.tool()
def crawl_search(query: str, platform: str = "web", limit: int = 10) -> str:
    """Federated 59-platform search via Tier-0 APIs + ddgs + openserp + mcporter + opencli + true Per-Source RRF + Rust rensa + RTX Qwen3 rerank."""
    from wsc.search.deep_research import federated_search

    return _j(federated_search(query, platform=platform, limit=limit))


@mcp.tool()
def crawl_memory_search(query: str, limit: int = 8, url_prefix: str = "") -> str:
    """Hybrid semantic + BM25 search over LanceDB (`passages_v4`) powered by local RTX 5070 Ti Qwen3."""
    from wsc.store.memory import MemoryStore

    return _j(MemoryStore().search(query, limit=limit, url_prefix=url_prefix))


@mcp.tool()
def crawl_memory_ingest(url: str, markdown: str, title: str = "") -> str:
    """Ingest Markdown content into LanceDB (`passages_v4`) with RTX 5070 Ti Qwen3 embeddings and Tantivy CJK FTS index."""
    from wsc.store.memory import MemoryStore

    return _j(MemoryStore().ingest(url=url, title=title, markdown=markdown))


@mcp.tool()
def crawl_vision_locate(screenshot_path: str, target_description: str, width: int = 1920, height: int = 1080, app: str = "", pid: int = 0) -> str:
    """Locate a desktop UI control via live CuaDriver UIA first (0 GPU, read-only), else local RTX 5070 Ti Qwen3-VL loopback."""
    from wsc.desktop.cua_vision import resolve_click_target

    safe_shot: str | None = None
    if screenshot_path:
        checked, err = _check_mcp_local_path(screenshot_path)
        if err or checked is None:
            return _j({"found": False, "error": err or "blocked_path"})
        safe_shot = str(checked)
    return _j(
        resolve_click_target(
            uia_match=None,
            screenshot_path=safe_shot,
            target_description=target_description,
            width=width,
            height=height,
            app=app,
            pid=(pid if pid and pid > 0 else None),
        )
    )


@mcp.tool()
def crawl_watch(action: str = "list", url: str = "", label: str = "") -> str:
    """Zero-token URL change monitor (`add`|`list`|`check`) with real `If-None-Match` 304 and single-truth archive diff."""
    from wsc.kernel.cache import watch_add, watch_list
    from wsc.kernel.net_guard import NetGuardError, validate_public_url
    from wsc.surfaces.cli import _watch_check_one

    act = (action or "list").strip().lower()
    if act == "list":
        return _j({"ok": True, "watches": watch_list()})
    if act == "add":
        if not url:
            return _j({"ok": False, "error": "url required"})
        try:
            clean_u, _ = validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError as exc:
            return _j({"ok": False, "error": exc.reason})
        return _j(watch_add(clean_u, label=label))
    if act == "check":
        targets = [url] if url else [w["url"] for w in watch_list()]
        out = [_watch_check_one(u) for u in targets]
        succeeded = sum(1 for r in out if r.get("ok"))
        failed = len(out) - succeeded
        return _j({"ok": failed == 0, "checked": len(out), "succeeded": succeeded, "failed": failed, "results": out})
    return _j({"ok": False, "error": f"unknown action: {act}"})


@mcp.tool()
def crawl_map(domain: str, query: str = "", source: str = "sitemap+cc", max_urls: int = 50) -> str:
    """Firecrawl `/map` equivalent via Crawl4AI AsyncUrlSeeder (sitemap + Common Crawl + BM25 scoring, 0 browser)."""
    from wsc.fetch.browsers_crawl import map_site

    return _j(map_site(domain, source=source, query=query, max_urls=max_urls))


@mcp.tool()
def crawl_batch(urls: list[str], engine: str = "crawl4ai", query: str = "", max_concurrency: int = 4, ingest_memory: bool = False) -> str:
    """RAM-bounded parallel batch crawl via Crawl4AI MemoryAdaptiveDispatcher or Scrapling AsyncStealthySession."""
    if engine.strip().lower() == "scrapling":
        from wsc.fetch.browsers_stealth import fetch_batch_stealth
        from wsc.store.pipeline import attach_ingestion

        res = fetch_batch_stealth(urls, max_pages=max_concurrency)
        if ingest_memory and res.get("pages"):
            attach_ingestion(res)
        return _j(res)
    from wsc.store.pipeline import crawl_batch as _crawl_batch

    return _j(_crawl_batch(urls, query=query, max_concurrency=max_concurrency, ingest_memory=ingest_memory))


@mcp.tool()
def crawl_discover_apis(url: str, replay: bool = False) -> str:
    """Discover Shadow XHR/JSON APIs via Scrapling `StealthySession(record_requests=True)` or replay cached GET route over pure HTTP."""
    from wsc.fetch.shadow_api import discover_shadow_apis, replay_shadow_api

    return _j(replay_shadow_api(url) if replay else discover_shadow_apis(url))


@mcp.tool()
def crawl_doctor() -> str:
    """Inspect OSS modules, UsedBy contracts, binaries, RTX 5070 Ti Vulkan GPU, models, CuaDriver, and Tailnet peers."""
    from wsc.desktop.cua_vision import find_cua_driver
    from wsc.governance.audit import load_or_run_audit
    from wsc.gpu import probe_vulkan
    from wsc.kernel.tailnet import probe_tailnet_peers

    return _j({
        "audit": load_or_run_audit(),
        "gpu": probe_vulkan(),
        "cua_driver": find_cua_driver(),
        "tailnet_peers": probe_tailnet_peers(),
    })


def run_stdio_isolated(server: MCPServer) -> None:
    """Run MCP stdio transport on a dedicated dup'd `fd=1` stream while redirecting `sys.stdout` to `sys.stderr` so third-party prints never break JSON-RPC."""
    import anyio
    from io import TextIOWrapper
    from mcp.server.stdio import stdio_server

    raw_out_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = TextIOWrapper(os.fdopen(raw_out_fd, "wb", buffering=0), encoding="utf-8", line_buffering=True)
    sys.stdout = sys.stderr

    low = getattr(server, "_lowlevel_server", None) or getattr(server, "_mcp_server")

    async def _serve() -> None:
        async with stdio_server(stdout=anyio.wrap_file(proto_out)) as (read_stream, write_stream):
            await low.run(
                read_stream,
                write_stream,
                low.create_initialization_options(),
            )

    try:
        anyio.run(_serve)
    finally:
        try:
            proto_out.close()
        except Exception:
            pass


def main() -> None:
    transport = os.environ.get("WSC_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "streamable-http":
        mcp.run(transport="streamable-http")
    else:
        run_stdio_isolated(mcp)


if __name__ == "__main__":
    main()
