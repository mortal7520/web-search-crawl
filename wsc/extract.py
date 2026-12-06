"""Structured HTML extraction (`Scrapling` adaptive / `Crawl4AI` JsonCss / `defuddle`), HAR 1.2 shadow-API compilation, and document/media conversion (`pdf_oxide` Rust -> `markitdown` -> `yt-dlp`)."""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.config import APP_ROOT, find_bin, is_module_enabled, run_cmd
from wsc.net_guard import NetGuardError, scrub_credentials, validate_public_url

_SEG_ID_RE = re.compile(r"^(?:\d+|[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,})$", re.I)


def extract_css(html: str, *, selectors: dict[str, str], url: str = "", adaptive: bool = False) -> dict[str, list[str]]:
    """Extract fields from HTML using `Scrapling.Selector` with real adaptive self-healing persistence when `adaptive=True`."""
    from scrapling.parser import Selector

    doc = Selector(html, url=url or "https://local.invalid/", adaptive=adaptive)
    out: dict[str, list[str]] = {}
    for field, css in selectors.items():
        nodes = doc.css(css, identifier=field, adaptive=adaptive, auto_save=adaptive) if adaptive else doc.css(css)
        vals = [str(getattr(n, "text", "") or n.get() or "").strip() for n in nodes]
        out[field] = [v for v in vals if v]
    return out


def extract_crawl4ai_schema(html: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract structured records using official `Crawl4AI` `JsonCssExtractionStrategy` (Apache-2.0)."""
    from crawl4ai.extraction_strategy import JsonCssExtractionStrategy

    strat = JsonCssExtractionStrategy(schema)
    return list(strat.extract(url="", html_content=html))


def compile_har_routes(har_path: str | Path) -> list[dict[str, Any]]:
    """Compile browser HAR 1.2 JSON captures into parameterized same-site JSON GET route templates (Unbrowse pattern)."""
    raw = json.loads(Path(har_path).read_text(encoding="utf-8"))
    entries = (raw.get("log") or {}).get("entries") or []
    seen: set[tuple[str, str]] = set()
    routes: list[dict[str, Any]] = []
    for e in entries:
        req = e.get("request") or {}
        resp = e.get("response") or {}
        method = str(req.get("method") or "GET").upper()
        url = str(req.get("url") or "").strip()
        mime = str(((resp.get("content") or {}).get("mimeType") or "")).lower()
        if method != "GET" or "json" not in mime:
            continue
        try:
            clean, _ = validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError:
            continue
        sp = urllib.parse.urlsplit(clean)
        segs = [("{id}" if _SEG_ID_RE.match(s) else s) for s in sp.path.split("/")]
        tpl = "/".join(segs)
        key = (sp.netloc.lower(), tpl)
        if key not in seen:
            seen.add(key)
            routes.append({"host": sp.netloc.lower(), "path_template": tpl, "sample_url": scrub_credentials(clean), "status": int(resp.get("status") or 200)})
    return routes


def extract_defuddle(html: str, *, url: str = "") -> str:
    """Clean HTML via installed `defuddle.cmd` CLI (MIT) when available."""
    exe = find_bin("defuddle.cmd", "defuddle")
    if not exe or not html.strip():
        return ""
    try:
        rc, out_b, _ = run_cmd([exe, "parse", "--md", "-"], stdin_bytes=html.encode("utf-8"), timeout=20.0)
        return out_b.decode("utf-8", errors="replace").strip() if rc == 0 else ""
    except Exception:
        return ""


def _convert_docling_isolated(path: Path, *, timeout: float = 120.0) -> dict[str, Any] | None:
    """Invoke already-installed isolated `D:\\Apps\\WebSearchCrawl\\venvs\\docling` venv for complex table/OCR PDFs (0 main-process RAM bloat)."""
    py = APP_ROOT / "venvs" / "docling" / ("Scripts/python.exe" if Path(r"C:\Windows").exists() else "bin/python")
    if not py.is_file():
        return None
    code = (
        "import sys; from docling.document_converter import DocumentConverter; "
        "res = DocumentConverter().convert(sys.argv[1]); "
        "print(res.document.export_to_markdown())"
    )
    try:
        rc, out_b, err_b = run_cmd([str(py), "-c", code, str(path)], timeout=timeout, max_stdout=16 * 1024 * 1024)
        if rc == 0 and (md := out_b.decode("utf-8", errors="replace").strip()):
            return {"ok": True, "engine": "docling_isolated_venv", "path": str(path), "chars": len(md), "markdown": md}
        return {"ok": False, "engine": "docling_isolated_venv", "path": str(path), "error": err_b.decode("utf-8", "replace").strip()[:240], "markdown": ""}
    except Exception as exc:
        return {"ok": False, "engine": "docling_isolated_venv", "path": str(path), "error": str(exc), "markdown": ""}


def convert_document(path: str | Path, *, deep: bool = False) -> dict[str, Any]:
    """Convert PDF/Office/Markdown files via Rust `pdf_oxide`, optional isolated `IBM Docling` (`deep=True`), and `markitdown`."""
    if not is_module_enabled("doc_rust"):
        return {"ok": False, "error": "detached: doc_rust disabled", "markdown": ""}
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {"ok": False, "error": f"file not found: {p}", "markdown": ""}

    if deep:
        if doc_res := _convert_docling_isolated(p):
            if doc_res.get("ok"):
                return doc_res

    if p.suffix.lower() == ".pdf":
        try:
            import pdf_oxide

            doc = pdf_oxide.PdfDocument(str(p))
            md = doc.to_markdown_all() if hasattr(doc, "to_markdown_all") else "\n\n".join(doc.to_markdown(i) for i in range(doc.page_count()))
            return {"ok": True, "engine": "pdf_oxide_rust", "path": str(p), "chars": len(md), "markdown": md}
        except Exception:
            pass

    try:
        from markitdown import MarkItDown

        res = MarkItDown().convert(str(p))
        md = str(getattr(res, "text_content", "") or "").strip()
        return {"ok": True, "engine": "markitdown", "path": str(p), "chars": len(md), "markdown": md}
    except Exception as exc:
        return {"ok": False, "engine": "markitdown", "path": str(p), "error": str(exc), "markdown": ""}


def fetch_media_meta(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """Extract video/podcast metadata and subtitle list directly via `yt-dlp`."""
    try:
        clean_url, _ = validate_public_url(url, allow_private=False)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}")}
    exe = find_bin("yt-dlp.cmd", "yt-dlp.exe", "yt-dlp")
    if not exe:
        return {"ok": False, "error": "yt-dlp not installed"}
    try:
        rc, out_b, err_b = run_cmd([exe, "--dump-single-json", "--skip-download", "--no-warnings", clean_url], timeout=timeout)
        if rc != 0:
            return {"ok": False, "error": err_b.decode("utf-8", "replace").strip()[:240]}
        info = json.loads(out_b.decode("utf-8", "replace"))
        return {
            "ok": True,
            "engine": "yt-dlp",
            "title": info.get("title") or "",
            "uploader": info.get("uploader") or "",
            "duration": info.get("duration") or 0,
            "url": clean_url,
            "subtitles": sorted(list((info.get("subtitles") or {}).keys()) + list((info.get("automatic_captions") or {}).keys()))[:20],
            "description": str(info.get("description") or "")[:1200],
        }
    except Exception as exc:
        return {"ok": False, "error": scrub_credentials(str(exc))}
