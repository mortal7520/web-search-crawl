"""Read a pinned arXiv version or an explicit public PDF under the same HTTP and WARC policy."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from warcio.archiveiterator import ArchiveIterator

from wsc.fetch.router import fetch
from wsc.kernel.net_guard import scrub_credentials
from wsc.kernel.registry import is_module_enabled
from wsc.store.docs_media import convert_document

_MAX_SIZE = 8 * 1024 * 1024


def read_paper(version, phrase, column):
    if not re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}v[1-9][0-9]{0,5}", version):
        return {"ok": False, "error": "invalid_paper_version"}
    return _read_pdf(f"https://arxiv.org/pdf/{version}", phrase, column, version=version)


def read_pdf(url, phrase, column, *, page=None, timeout=20):
    return _read_pdf(url, phrase, column, page=page, timeout=timeout)


def _read_pdf(url, phrase, column, *, version="", page=None, timeout=20):
    """The caller supplies a validated public URL, never a local path or a search result."""
    info = {"ok": False, "url": url, "version": version, "status": 0}
    if not all(is_module_enabled(m) for m in ("doc_rust", "warc_io", "http_wreq")):
        return {**info, "error": "paper_module_disabled"}
    try:
        with TemporaryDirectory(prefix="wsc-paper-") as tmp:
            archive = Path(tmp) / "source.warc"
            response = fetch(url, engine="http", respect_robots=True, exact_url=True, timeout=min(timeout, 20),
                             headers={"Accept": "application/pdf"}, archive=False, use_cache=False,
                             record_warc=archive)
            info["status"] = response.status
            # The HTTP text decoder sees binary PDF bytes as broken prose.
            # Never use that prose. Only a verified PDF record may go to PDFium.
            if response.status != 200 or (response.error and response.error != "low_quality: invalid_bytes"):
                return {**info, "error": "pdf_read_failed"}
            if response.url != url or response.meta.get("final_url") != url:
                return {**info, "error": "unverified_pdf_url"}
            if not response.meta.get("warc_recorded") or response.meta.get("warc_skipped_policy"):
                return {**info, "error": "pdf_archive_unavailable"}
            with archive.open("rb") as fh:
                rec = next(iter(ArchiveIterator(fh)))
                if (rec.rec_type != "response" or rec.rec_headers.get_header("WARC-Target-URI") != url
                        or rec.http_headers.get_statuscode() != "200" or
                        (rec.http_headers.get_header("Content-Type") or "").split(";")[0].strip().lower()
                        != "application/pdf"):
                    return {**info, "error": "unverified_pdf_record"}
                raw = rec.raw_stream.read(_MAX_SIZE + 1)
            if len(raw) > _MAX_SIZE or not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-1024:]:
                return {**info, "error": "invalid_or_oversize_pdf"}
            path = Path(tmp) / "paper.pdf"
            path.write_bytes(raw)
            if version:
                stamp = convert_document(path, find="arXiv:" + version, page=1)
                if not stamp.get("ok") or not re.search(
                        r"(?m)^arXiv:" + re.escape(version) + r"(?=\s)", stamp["markdown"]):
                    return {**info, "error": "unverified_pdf_version"}
            info.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw), verified=bool(version),
                        file_verified=True, requested_page=page)
            result = convert_document(path, find=phrase, column=column, page=page)
            if not result["ok"]:
                return {**info, "error": result["error"], "empty_pages": result.get("empty_pages", []),
                        "truncated": result.get("truncated", False)}
            # Changing even one earlier character destroys the offset mapping.
            if scrub_credentials(result["markdown"]) != result["markdown"]:
                return {**info, "error": "pdf_excerpt_redacted"}
            return {**info, "ok": True, "matches": result["matches"], "total_pages": result["total_pages"],
                    "reading": result.get("reading", {}),
                    "empty_pages": result["empty_pages"], "truncated": result["truncated"],
                    "excerpt": result["markdown"]}
    except (OSError, ValueError, StopIteration, TimeoutError):
        return {**info, "error": "pdf_processing_failed"}
