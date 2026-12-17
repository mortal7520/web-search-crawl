"""L4a 4-stage document & media pipeline: Rust `pdf_oxide` -> local RTX GPU OCR (`LightOnOCR-3` / `Qwen3-VL` loopback) -> isolated `IBM Docling` venv (`--deep`) -> `markitdown` + `yt-dlp` (ZERO `.cmd` injection)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from wsc.gpu import get_sidecar
from wsc.kernel.config import APP_ROOT, find_bin, run_cmd, safe_is_file
from wsc.kernel.net_guard import NetGuardError, scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def _convert_docling_isolated(path: Path, *, timeout: float = 120.0) -> dict[str, Any] | None:
    """Invoke isolated `APP_ROOT/venvs/docling` venv for complex table/OCR PDFs (0 main-process PyTorch RAM)."""
    py = APP_ROOT / "venvs" / "docling" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not safe_is_file(py):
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
        return {"ok": False, "engine": "docling_isolated_venv", "path": str(path), "error": err_b.decode("utf-8", errors="replace").strip()[:240], "markdown": ""}
    except Exception as exc:
        return {"ok": False, "engine": "docling_isolated_venv", "path": str(path), "error": str(exc), "markdown": ""}


def _ocr_pdf_gpu(path: Path, *, max_pages: int = 8) -> dict[str, Any] | None:
    """Render scanned PDF pages to temp PNGs and transcribe via local loopback RTX GPU OCR (reporting explicit page coverage)."""
    try:
        sc = get_sidecar("ocr", timeout=45.0)
    except Exception:
        return None
    if sc is None:
        return None
    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
    except Exception:
        return None
    parts: list[str] = []
    total_pages = 0
    processed_pages = 0
    try:
        doc = pdfium.PdfDocument(str(path))
        total_pages = len(doc)
        n = total_pages if int(max_pages) <= 0 else min(total_pages, int(max_pages))
        with tempfile.TemporaryDirectory(prefix="wsc-ocr-") as td:
            for i in range(n):
                img_path = Path(td) / f"page_{i + 1}.png"
                doc[i].render(scale=2.0).to_pil().save(img_path)
                page_md = sc.ocr_image(img_path)
                processed_pages += 1
                if page_md:
                    parts.append(f"<!-- Page {i + 1} -->\n{page_md}")
    except Exception as exc:
        return {
            "ok": False,
            "engine": "rtx_vulkan:gpu_ocr",
            "path": str(path),
            "total_pages": total_pages,
            "processed_pages": processed_pages,
            "truncated": total_pages > processed_pages,
            "error": str(exc),
            "markdown": "",
        }
    if not parts:
        return None
    md = "\n\n".join(parts)
    return {
        "ok": True,
        "engine": "rtx_vulkan:gpu_ocr",
        "path": str(path),
        "chars": len(md),
        "total_pages": total_pages,
        "processed_pages": processed_pages,
        "truncated": total_pages > processed_pages,
        "markdown": md,
    }


def read_document(target: str | Path, *, captions=False, track=None, **opts):
    """Shared dispatch after the caller's local path check."""
    if captions or track is not None:
        from wsc.store.captions import find_caption

        if not is_module_enabled("doc_rust"):
            return {"ok": False, "error": "detached: doc_rust disabled"}
        if (not captions or any(opts.get(k) for k in ("scan", "ocr", "deep"))
                or opts.get("page") is not None or opts.get("column", "full") != "full"):
            return {"ok": False, "error": "invalid_caption_scope"}
        return find_caption(str(target), opts.get("find"), track)
    if str(target).startswith(("http://", "https://")):
        if (opts.get("scan") or opts.get("find") is not None or opts.get("page") is not None
                or opts.get("column", "full") != "full"):
            return {"ok": False, "error": "find_requires_local_pdf_text_layer"}
        return fetch_media_meta(str(target))
    return convert_document(target, **opts)


def convert_document(path: str | Path, *, deep: bool = False, ocr: bool = False,
                     find: str | None = None, page: int | None = None, column: str = "full",
                     scan: bool = False) -> dict[str, Any]:
    """Convert PDF/Image/Office/Markdown via `pdf_oxide` (Rust) -> RTX GPU OCR -> isolated `IBM Docling` -> `markitdown`."""
    if not is_module_enabled("doc_rust"):
        return {"ok": False, "error": "detached: doc_rust disabled", "markdown": ""}
    p = Path(path).expanduser().resolve()
    if not safe_is_file(p):
        return {"ok": False, "error": f"file not found: {p}", "markdown": ""}

    suffix = p.suffix.lower()
    if scan:
        from wsc.store.scan import scan_file
        if deep or ocr or suffix not in {".pdf", ".png", ".jpg", ".jpeg"}:
            return {"ok": False, "error": "invalid_scan_scope", "markdown": ""}
        return {"markdown": "", **scan_file(p, find, page, column)}
    if find is not None or page is not None or column != "full":
        if suffix != ".pdf" or deep or ocr:
            return {"ok": False, "error": "find_requires_local_pdf_text_layer", "markdown": ""}
        if not find or not find.strip() or len(find) > 256 or column not in {"full", "left", "right"}:
            return {"ok": False, "error": "invalid_pdf_lookup", "markdown": ""}
        # PDFium may already be rendering OCR in this process. Keep the
        # text lookup isolated and pass the query via stdin, never argv.
        worker = Path(__file__).with_name("pdf_passage.py")
        payload = json.dumps([str(p), find, page, column]).encode()
        result = {"path": str(p), "engine": "pdfium_text", "markdown": ""}
        try:
            rc, out, _ = run_cmd([sys.executable, "-I", "-B", str(worker)], stdin_bytes=payload,
                                 timeout=20, max_stdout=256 * 1024)
        except TimeoutError:
            return {**result, "ok": False, "error": "pdf_lookup_timeout"}
        except OSError:
            return {**result, "ok": False, "error": "pdf_worker_unavailable"}
        if rc == 0:
            try:
                return {**result, **json.loads(out)}
            except (ValueError, TypeError):
                pass
        return {**result, "ok": False, "error": "pdf_lookup_failed", "returncode": rc}
    if suffix in _IMAGE_EXTS:
        if sc := get_sidecar("ocr", timeout=45.0):
            try:
                md = sc.ocr_image(p)
                if md:
                    return {"ok": True, "engine": "rtx_vulkan:gpu_ocr", "path": str(p), "chars": len(md), "markdown": md}
            except Exception as exc:
                return {"ok": False, "engine": "rtx_vulkan:gpu_ocr", "path": str(p), "error": str(exc), "markdown": ""}
        return {"ok": False, "engine": "rtx_vulkan:gpu_ocr", "path": str(p), "error": "local GPU OCR sidecar unavailable", "markdown": ""}

    docling_err = ""
    if deep:
        doc_res = _convert_docling_isolated(p)
        if doc_res and doc_res.get("ok"):
            return doc_res
        if doc_res:
            docling_err = str(doc_res.get("error") or "docling_failed")

    if suffix == ".pdf":
        if ocr:
            if gpu_res := _ocr_pdf_gpu(p):
                if gpu_res.get("ok"):
                    return gpu_res
        try:
            import pdf_oxide

            doc = pdf_oxide.PdfDocument(str(p))
            md = doc.to_markdown_all() if hasattr(doc, "to_markdown_all") else "\n\n".join(doc.to_markdown(i) for i in range(doc.page_count()))
            if len(md.strip()) < 60:
                if gpu_res := _ocr_pdf_gpu(p):
                    if gpu_res.get("ok"):
                        return gpu_res
            out: dict[str, Any] = {"ok": True, "engine": "pdf_oxide_rust", "path": str(p), "chars": len(md), "markdown": md}
            if docling_err:
                out["docling_fallback_reason"] = docling_err
            return out
        except Exception:
            pass

    try:
        from markitdown import MarkItDown

        res = MarkItDown().convert(str(p))
        md = str(getattr(res, "text_content", "") or "").strip()
        out = {"ok": True, "engine": "markitdown", "path": str(p), "chars": len(md), "markdown": md}
        if docling_err:
            out["docling_fallback_reason"] = docling_err
        return out
    except Exception as exc:
        return {"ok": False, "engine": "markitdown", "path": str(p), "error": str(exc), "markdown": ""}


def fetch_media_meta(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """Extract video/podcast metadata and subtitles via native `yt-dlp.exe` / `yt-dlp` (ZERO `.cmd` injection + `--` separator)."""
    try:
        clean_url, _ = validate_public_url(url, allow_private=False)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}")}
    exe = find_bin("yt-dlp.exe", "yt-dlp")
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return {"ok": False, "error": "native yt-dlp binary not installed"}
    try:
        rc, out_b, err_b = run_cmd([exe, "--dump-single-json", "--skip-download", "--no-warnings", "--", clean_url], timeout=timeout)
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
