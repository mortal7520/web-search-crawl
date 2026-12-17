"""L0 single-truth ISO 28500 WARC + SHA-256 content-addressed archive (`warcio` Apache-2.0) with file locking and header redaction."""

from __future__ import annotations

import hashlib
import http
import io
import os
import threading
from pathlib import Path
from typing import Any

from warcio.archiveiterator import ArchiveIterator
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from wsc.kernel.config import ARCHIVE_DIR, decode_http_bytes, file_lock
from wsc.kernel.net_guard import scrub_credentials
from wsc.kernel.registry import is_module_enabled

_STRIP_ARCHIVE_HEADERS = frozenset({
    "set-cookie",
    "cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
    "content-encoding",
    "transfer-encoding",
    "content-length",
    "x-wsc-final-url",
})
_MAX_REPLAY_BYTES = 16 * 1024 * 1024


def _clean_headers(headers: dict[str, str] | None) -> list[tuple[str, str]]:
    raw = headers or {"Content-Type": "text/html; charset=utf-8"}
    out: list[tuple[str, str]] = []
    for k, v in raw.items():
        lk = str(k).strip().lower()
        if lk in _STRIP_ARCHIVE_HEADERS:
            continue
        out.append((str(k), scrub_credentials(str(v))))
    return out


def store_markdown_blob(markdown: str, *, archive_dir: Path | None = None) -> str:
    """Persist canonical Markdown once under content-addressed SHA-256 path; return short 16-char ref."""
    if not is_module_enabled("warc_io") or not (markdown or "").strip():
        return ""
    raw = markdown.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    ref = digest[:16]
    root = (archive_dir or ARCHIVE_DIR) / "blobs" / ref[:2]
    target = root / f"{ref}.md"
    if not target.is_file():
        root.mkdir(parents=True, exist_ok=True)
        tmp = root / f".{ref}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_bytes(raw)
        tmp.replace(target)
    return ref


def read_markdown_blob(ref: str, *, archive_dir: Path | None = None) -> str:
    clean = (ref or "").strip().lower()
    if len(clean) < 8 or not all(c in "0123456789abcdef" for c in clean):
        return ""
    target = (archive_dir or ARCHIVE_DIR) / "blobs" / clean[:2] / f"{clean}.md"
    if not target.is_file():
        return ""
    try:
        # Preserve the exact characters used for the digest and citation offsets.
        with target.open(encoding="utf-8", errors="replace", newline="") as stream:
            return stream.read()
    except OSError:
        return ""


def write_response(
    warc_path: str | Path,
    *,
    url: str,
    status: int,
    body: bytes,
    headers: dict[str, str] | None = None,
) -> Path | None:
    """Append one HTTP response record to a `.warc.gz` archive with file locking and sensitive-header redaction."""
    if not is_module_enabled("warc_io"):
        return None
    out = Path(warc_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    code = int(status)
    try:
        phrase = http.HTTPStatus(code).phrase
    except ValueError:
        phrase = "OK"
    http_headers = StatusAndHeaders(f"{code} {phrase}", _clean_headers(headers), protocol="HTTP/1.1")
    lock_path = out.with_suffix(out.suffix + ".lock")
    with file_lock(lock_path, timeout=15.0):
        with out.open("ab") as fh:
            writer = WARCWriter(fh, gzip=str(out).lower().endswith(".gz"))
            rec = writer.create_warc_record(
                scrub_credentials(url),
                "response",
                payload=io.BytesIO(body),
                http_headers=http_headers,
            )
            writer.write_record(rec)
    return out


def replay_url(warc_path: str | Path, target_url: str | None = None, *, max_bytes: int = _MAX_REPLAY_BYTES) -> list[dict[str, Any]]:
    """Read response records from a WARC/WARC.GZ archive with bounded decompression (prevents gzip bombs)."""
    p = Path(warc_path)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    with p.open("rb") as fh:
        for rec in ArchiveIterator(fh):
            if rec.rec_type != "response":
                continue
            uri = str(rec.rec_headers.get_header("WARC-Target-URI") or "")
            if target_url and uri != target_url:
                continue
            raw = rec.content_stream().read(max_bytes + 1)
            truncated = len(raw) > max_bytes
            if truncated:
                raw = raw[:max_bytes]
            status = int(rec.http_headers.get_statuscode()) if rec.http_headers else 200
            hdrs = {k.lower(): v for k, v in (rec.http_headers.headers if rec.http_headers else [])}
            out.append({
                "url": uri,
                "status": status,
                "headers": hdrs,
                "body": decode_http_bytes(raw, hdrs.get("content-type", "")),
                "bytes": len(raw),
                "truncated": truncated,
            })
    return out
