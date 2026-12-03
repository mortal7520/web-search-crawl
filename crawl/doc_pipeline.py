"""Permissive-First V2 document conversion router:
  Tier 1 (Digital PDF, <5 ms): pdf_oxide 0.3.78 (MIT OR Apache-2.0)
  Tier 2 (Multi-format Office/HTML/Layout PDF): xberg 1.5.5 (MIT, base wheel only) -> anymd / MarkItDown (MIT)
  Tier 3 (Scanned / Complex Tables / --doc-deep): lazy-warm docling_worker HTTP singleton (MIT, force_ocr=False)
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from core.env import APP_ROOT, SRC_ROOT, STATE_DIR, find_anymd_js, find_node, free_port
from core.locking import file_lock
from core.subproc import BoundedSubprocessError, run_bounded

DOCLING_PYTHON = APP_ROOT / "venvs" / "docling" / "Scripts" / "python.exe"
DOCLING_WORKER = SRC_ROOT / "crawl" / "docling_worker.py"
DOCLING_STATE = STATE_DIR / "docling_worker.json"


def docling_available() -> bool:
    return DOCLING_PYTHON.is_file() and DOCLING_WORKER.is_file()


def is_low_density_extraction(markdown: str, *, file_size_bytes: int) -> bool:
    """Detect scanned or image-only PDFs where digital text extraction yielded near-empty output."""
    text = (markdown or "").strip()
    if len(text) < 40:
        return True
    if file_size_bytes > 200_000 and len(text) < 250:
        return True
    return False


def _run_pdf_oxide(local_src: Path) -> str:
    try:
        from pdf_oxide import PdfDocument

        doc = PdfDocument(str(local_src))
        # Prefer full-document markdown if supported, else page-by-page
        if hasattr(doc, "to_markdown_all"):
            md = str(doc.to_markdown_all() or "").strip()
            if md:
                return md
        parts: list[str] = []
        n_pages = int(doc.page_count() if callable(getattr(doc, "page_count", None)) else getattr(doc, "page_count", 0))
        for i in range(n_pages):
            if hasattr(doc, "to_markdown"):
                chunk = str(doc.to_markdown(i) or "").strip()
            elif hasattr(doc, "extract_text"):
                chunk = str(doc.extract_text(i) or "").strip()
            else:
                chunk = ""
            if chunk:
                parts.append(chunk)
        return "\n\n".join(parts).strip()
    except Exception:
        return ""


def _run_xberg(local_src: Path) -> str:
    try:
        import asyncio
        import concurrent.futures
        import mimetypes
        import xberg

        mime, _ = mimetypes.guess_type(str(local_src))
        inp = xberg.ExtractInput(
            kind=xberg.ExtractInputKind.BYTES,
            bytes=local_src.read_bytes(),
            filename=local_src.name,
            mime_type=mime or "application/octet-stream",
        )
        coro = xberg.extract(inp)
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                res = pool.submit(asyncio.run, coro).result()
        except RuntimeError:
            res = asyncio.run(coro)
        docs = getattr(res, "results", None) or []
        if docs:
            return str(getattr(docs[0], "content", "") or "").strip()
    except Exception:
        return ""
    return ""


def _run_anymd(local_src: Path, timeout: float) -> str:
    anymd_js = find_anymd_js()
    node_bin = find_node()
    if not (anymd_js and node_bin):
        return ""
    try:
        rc, out_b, _err_b = run_bounded([node_bin, anymd_js, str(local_src)], timeout=timeout)
        cand = out_b.decode("utf-8", "replace").strip()
        return cand if rc == 0 else ""
    except BoundedSubprocessError:
        return ""


def _run_markitdown(local_src: Path) -> str:
    try:
        from markitdown import MarkItDown

        res = MarkItDown().convert(str(local_src))
        return str(getattr(res, "text_content", "") or "").strip()
    except Exception:
        return ""


def _try_warm_docling_http(local_src: Path, timeout: float) -> tuple[str, str] | None:
    if not DOCLING_STATE.is_file():
        return None
    try:
        st = json.loads(DOCLING_STATE.read_text(encoding="utf-8"))
        port = int(st.get("port") or 0)
        token = str(st.get("token") or "")
        if not (port and token):
            return None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/convert",
            data=json.dumps({"path": str(local_src)}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8"))
            if obj.get("ok") and obj.get("markdown"):
                return str(obj["markdown"]).strip(), ""
            return "", str(obj.get("error") or "docling_http_empty")
    except Exception:
        return None


def _run_docling(local_src: Path, timeout: float) -> tuple[str, str]:
    if not docling_available():
        return "", "docling_venv_missing"
    # Fast warm HTTP singleton if already running (eliminates 10-15s cold torch import)
    warm = _try_warm_docling_http(local_src, timeout=timeout)
    if warm is not None and warm[0]:
        return warm
    try:
        doc_env = {**os.environ, "TQDM_DISABLE": "1", "HF_HUB_DISABLE_PROGRESS_BARS": "1"}
        with file_lock(STATE_DIR / "docling.lock"):
            rc, out_b, err_b = run_bounded(
                [str(DOCLING_PYTHON), str(DOCLING_WORKER), str(local_src)],
                env=doc_env,
                timeout=timeout,
                max_stdout=8 * 1024 * 1024,
                max_stderr=2 * 1024 * 1024,
                max_total=10 * 1024 * 1024,
            )
        raw = out_b.decode("utf-8", "replace").strip()
        if rc == 0 and raw:
            obj = json.loads(raw)
            if obj.get("ok") and obj.get("markdown"):
                return str(obj["markdown"]).strip(), ""
            return "", str(obj.get("error") or "empty_markdown")
        err_txt = err_b.decode("utf-8", "replace").strip()[:240]
        return "", err_txt or f"docling_rc_{rc}"
    except (BoundedSubprocessError, ValueError, Exception) as exc:
        return "", f"{type(exc).__name__}: {exc}"


def convert_document(
    src_path: str | Path,
    *,
    backend: str = "auto",
    doc_deep: bool = False,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Convert local document file -> Markdown via Permissive-First V2 cascade."""
    p = Path(src_path).resolve()
    if not p.is_file():
        return {"ok": False, "backend": "", "markdown": "", "error": f"Document file not found: {src_path}"}

    ext = p.suffix.lower()
    size_bytes = p.stat().st_size

    if backend == "paddleocr-vl":
        return {
            "ok": False,
            "backend": "paddleocr-vl",
            "markdown": "",
            "error": "paddleocr-vl is an opt-in VLM backend requiring PaddleOCR GPU runtime (not bundled in lightweight default venv)",
        }
    if backend == "pdf_oxide":
        md = _run_pdf_oxide(p)
        return {"ok": bool(md), "backend": "pdf_oxide", "markdown": md, "error": "" if md else "pdf_oxide returned empty text"}
    if backend == "xberg":
        md = _run_xberg(p)
        return {"ok": bool(md), "backend": "xberg", "markdown": md, "error": "" if md else "xberg returned empty text"}
    if backend == "docling":
        md, derr = _run_docling(p, timeout=max(60.0, float(timeout)))
        return {"ok": bool(md), "backend": "docling", "markdown": md, "error": "" if md else (derr or "docling conversion failed")}

    # Deep layout/table mode -> isolated IBM Docling (with graceful fast fallback)
    if doc_deep and ext in {".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm"} and docling_available():
        md, _derr = _run_docling(p, timeout=max(90.0, float(timeout)))
        if md:
            return {"ok": True, "backend": "docling", "markdown": md, "error": ""}

    # Tier 1 Fast Path: Digital PDF -> pdf_oxide (sub-ms / low-ms MIT/Apache-2.0)
    if ext == ".pdf":
        md_ox = _run_pdf_oxide(p)
        if md_ox and not is_low_density_extraction(md_ox, file_size_bytes=size_bytes):
            return {"ok": True, "backend": "pdf_oxide", "markdown": md_ox, "error": ""}
        # Escalate low-density/scanned PDF to xberg -> Docling -> MarkItDown
        md_xb = _run_xberg(p)
        if md_xb and not is_low_density_extraction(md_xb, file_size_bytes=size_bytes):
            return {"ok": True, "backend": "xberg", "markdown": md_xb, "error": ""}
        if docling_available():
            md_dl, _ = _run_docling(p, timeout=max(90.0, float(timeout)))
            if md_dl:
                return {"ok": True, "backend": "docling", "markdown": md_dl, "error": ""}
        if md_ox:
            return {"ok": True, "backend": "pdf_oxide", "markdown": md_ox, "error": ""}

    # Tier 2 Fast Path: Multi-format Office/HTML -> xberg -> anymd -> MarkItDown
    if backend in {"auto", "anymd"}:
        md = _run_anymd(p, timeout=min(30.0, float(timeout)))
        if md:
            return {"ok": True, "backend": "anymd", "markdown": md, "error": ""}
    md_xb = _run_xberg(p)
    if md_xb:
        return {"ok": True, "backend": "xberg", "markdown": md_xb, "error": ""}
    if backend in {"auto", "markitdown"}:
        md = _run_markitdown(p)
        if md:
            return {"ok": True, "backend": "markitdown", "markdown": md, "error": ""}

    return {"ok": False, "backend": "", "markdown": "", "error": f"No converter succeeded for {p.name}"}
