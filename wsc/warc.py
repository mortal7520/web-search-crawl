"""ISO 28500 WARC record & deterministic offline replay backed directly by official `warcio` (Apache-2.0)."""

from __future__ import annotations

import http
import io
from pathlib import Path
from typing import Any

from warcio.archiveiterator import ArchiveIterator
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from wsc.config import is_module_enabled
from wsc.net_guard import scrub_credentials


def write_response(
    warc_path: str | Path,
    *,
    url: str,
    status: int,
    body: bytes,
    headers: dict[str, str] | None = None,
) -> Path | None:
    """Append one HTTP response record to a standard `.warc.gz` archive using `warcio.WARCWriter`."""
    if not is_module_enabled("warc_io"):
        return None
    out = Path(warc_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    code = int(status)
    try:
        phrase = http.HTTPStatus(code).phrase
    except ValueError:
        phrase = "OK"
    hdrs = [(str(k), str(v)) for k, v in (headers or {"Content-Type": "text/html; charset=utf-8"}).items()]
    http_headers = StatusAndHeaders(f"{code} {phrase}", hdrs, protocol="HTTP/1.1")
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


def replay_url(warc_path: str | Path, target_url: str | None = None) -> list[dict[str, Any]]:
    """Read response records from a WARC/WARC.GZ archive using `warcio.ArchiveIterator`."""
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
            raw = rec.content_stream().read()
            status = int(rec.http_headers.get_statuscode()) if rec.http_headers else 200
            hdrs = {k.lower(): v for k, v in (rec.http_headers.headers if rec.http_headers else [])}
            out.append({
                "url": uri,
                "status": status,
                "headers": hdrs,
                "body": raw.decode("utf-8", errors="replace"),
                "bytes": len(raw),
            })
    return out
