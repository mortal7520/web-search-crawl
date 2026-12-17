"""L5 Official `mcp` v2 `MCPServer` for `crawl-kit` with process-level `fd=1` stdio isolation (prevents third-party library `print()` from ever corrupting JSON-RPC framing)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("web-search-crawl")


def source_id() -> str:
    """Hash the code loaded at worker startup, independent of checkout and CRLF."""
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py"), key=lambda p: p.as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


_STARTED_WITH = source_id()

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
        if payload.get("ok") is False:
            minimal["ok"] = False
            if len(_j(minimal)) > max_chars:
                minimal.pop("total_chars")
        out_str = _j(minimal)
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
    page = fetch(
        url,
        engine=engine,
        timeout=timeout,
        proxy=proxy or None,
        use_cache=use_cache,
        respect_robots=respect_robots,
        record_warc=warc_path,
        use_gpu_clean=gpu_clean,
    )
    data = page.to_dict()
    data["ok"] = page.ok()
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
def crawl_doc(target: str, deep: bool = False, ocr: bool = False, max_chars: int = 24000,
              find: str | None = None, page: int | None = None, column: str = "full", scan: bool = False,
              captions: bool = False, track: int | None = None) -> str:
    """Find a local PDF phrase (first 50 pages or one 1-based page, column full/left/right). Set scan=true with find for local Windows OCR candidates on PDF/PNG/JPEG (first 8 pages or one page). Boxes are [left, top, right, bottom] in raster pixels. With captions=true and find, locate subtitle intervals in UTF-8 VTT/SRT or public HTML media (track is 1-based, not audio verification)."""
    from wsc.store.docs_media import read_document

    if target.lower().startswith("file:"):
        return _j({"ok": False, "error": "blocked_path: use a local path inside the allowed roots"})
    remote = target.startswith(("http://", "https://"))
    if not remote:
        safe_path, err = _check_mcp_local_path(target)
        if err or safe_path is None:
            return _j({"ok": False, "error": err or "blocked_path"})
        target = str(safe_path)
    result = read_document(target, captions=captions, track=track, deep=deep, ocr=ocr,
                           find=find, page=page, column=column, scan=scan)
    if remote and not captions:
        return _spill_large_result("crawl_media", result, max_chars=max_chars, text_field="description")
    return _spill_large_result("crawl_doc", result, max_chars=max_chars)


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
    from wsc.surfaces.watch import run_watch

    return _j(run_watch(action, url, label))


@mcp.tool()
def crawl_map(domain: str, query: str = "", source: str = "sitemap+cc", max_urls: int = 50) -> str:
    """Firecrawl `/map` equivalent via Crawl4AI AsyncUrlSeeder (sitemap + Common Crawl + BM25 scoring, 0 browser)."""
    from wsc.fetch.browsers_crawl import map_site

    return _j(map_site(domain, source=source, query=query, max_urls=max_urls))


@mcp.tool()
def crawl_batch(urls: list[str], engine: str = "crawl4ai", query: str = "", max_concurrency: int = 4, ingest_memory: bool = False) -> str:
    """Crawl4AI or Scrapling batch with robots checks. Inspect each ordered page's input_index, ok, error and meta.text_quality."""
    from wsc.store.pipeline import crawl_batch as _crawl_batch

    return _j(_crawl_batch(urls, engine=engine, query=query, max_concurrency=max_concurrency, ingest_memory=ingest_memory))


@mcp.tool()
def crawl_discover_apis(url: str, replay: bool = False) -> str:
    """Discover Shadow XHR/JSON APIs via Scrapling `StealthySession(record_requests=True)` or replay cached GET route over pure HTTP."""
    from wsc.fetch.shadow_api import discover_shadow_apis, replay_shadow_api

    return _j(replay_shadow_api(url) if replay else discover_shadow_apis(url))


@mcp.tool()
def crawl_doctor(runtime_only: bool = False) -> str:
    """Inspect local dependencies, or check worker freshness without audits or network probes."""
    runtime = {"source_id": _STARTED_WITH, "current": _STARTED_WITH == source_id(),
               "supervised": os.environ.get("WSC_MCP_SUPERVISED") == "1"}
    if runtime_only:
        return _j(runtime)
    from wsc.desktop.cua_vision import find_cua_driver
    from wsc.governance.audit import load_or_run_audit
    from wsc.gpu import probe_vulkan
    from wsc.kernel.tailnet import probe_tailnet_peers

    return _j({
        "runtime": runtime,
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
    from wsc.kernel.config import find_node

    if os.environ.get("WSC_MCP_TRANSPORT", "stdio").strip().lower() == "streamable-http":
        mcp.run(transport="streamable-http")
        return

    # The shared host opens a direct stdio session without a profile proxy.
    managed = os.environ.get("WSC_MCP_SUPERVISED") == "1"
    if not managed:
        node = find_node()
        if node:
            proxy = Path(__file__).with_name("mcp_proxy.mjs")
            entry = proxy.resolve().parents[2] / "crawl" / "mcp_server.py"
            profile = os.environ.get("WSC_MCP_PROFILE", "full")
            idle = os.environ.get("WSC_MCP_PROXY_IDLE_MS", "120000")
            if not idle.isdecimal() or not 0 < int(idle) <= 2_147_483_647:
                raise SystemExit("Invalid WSC_MCP_PROXY_IDLE_MS")
            command = [str(node), str(proxy), "--profile", profile, "--idle-ms", idle,
                       "--", sys.executable, "-B", str(entry)]
            raise SystemExit(subprocess.call(command))
        if os.environ.get("WSC_MCP_PROFILE", "full") != "full":
            raise SystemExit("MCP profile requires Node.js")
        print("No Node.js available. Restart crawl-kit after updates.", file=sys.stderr)
    run_stdio_isolated(mcp)


if __name__ == "__main__":
    main()
