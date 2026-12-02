"""ISO 28500 WARC (.warc.gz) archival store & deterministic zero-network offline replay.

Explicitly computes SHA-256 post-decompression (sidestepping warcio #74) and sanitizes
non-ASCII HTTP headers to ISO-8859-1 / ASCII safe strings (sidestepping warcio #128).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from core.env import APP_ROOT
from crawl.models import normalize_url

_LOCK = threading.RLock()
_STORES: dict[str, "WarcArchiveStore"] = {}


def default_warc_dir(warc_dir: str | Path | None = None) -> Path:
    if warc_dir is not None:
        return Path(warc_dir)
    env_p = os.environ.get("WSC_WARC_DIR")
    if env_p:
        return Path(env_p)
    return APP_ROOT / "work" / "warc"


def _sanitize_header_pairs(headers: dict[str, str] | None) -> list[tuple[str, str]]:
    """Sanitize header names/values to ASCII-safe RFC 9110 strings to avoid warcio #128 mangling."""
    out: list[tuple[str, str]] = []
    for k, v in (headers or {}).items():
        ks = str(k).strip().encode("ascii", "ignore").decode("ascii")
        if not ks or ks.lower() in ("transfer-encoding", "content-encoding", "content-length"):
            continue
        vs = str(v).replace("\r", " ").replace("\n", " ").strip()
        try:
            vs.encode("latin-1")
            safe_v = vs
        except UnicodeEncodeError:
            safe_v = vs.encode("utf-8").decode("latin-1", "replace")
            # Encode non-ASCII cleanly via percent/ascii representation for strict HTTP header hygiene
            safe_v = "".join(ch if 32 <= ord(ch) < 127 else f"%{(ord(ch) & 0xFF):02X}" for ch in vs.encode("utf-8").decode("latin-1"))
        out.append((ks, safe_v))
    return out


class WarcArchiveStore:
    """Append-only gzipped ISO 28500 WARC store indexed by URI, offset, and verified SHA-256."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = default_warc_dir(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "warc_index.db"
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS warc_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url_norm TEXT NOT NULL,
                url TEXT NOT NULL,
                status INT NOT NULL,
                warc_file TEXT NOT NULL,
                file_offset INT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                byte_len INT NOT NULL,
                headers_json TEXT DEFAULT '{}',
                archived_at REAL NOT NULL
            )"""
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_warc_url_ts ON warc_records(url_norm, archived_at DESC)")

    def _current_warc_path(self) -> Path:
        day = time.strftime("%Y%m%d", time.gmtime())
        return self.root / f"wsc-{day}.warc.gz"

    def archive_response(
        self,
        *,
        url: str,
        status: int,
        headers: dict[str, str] | None,
        body: bytes | str,
    ) -> dict[str, Any]:
        from warcio.statusandheaders import StatusAndHeaders
        from warcio.warcwriter import WARCWriter

        body_bytes = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
        # Compute digest strictly on decompressed raw payload bytes (avoids warcio #74)
        payload_sha256 = hashlib.sha256(body_bytes).hexdigest()
        norm = normalize_url(url) or url
        clean_headers = _sanitize_header_pairs(headers)
        clean_headers.append(("Content-Length", str(len(body_bytes))))
        http_headers = StatusAndHeaders(f"{int(status)} OK", clean_headers, protocol="HTTP/1.1")

        warc_path = self._current_warc_path()
        now = time.time()
        with self._lock:
            with open(warc_path, "ab") as fh:
                offset = fh.tell()
                writer = WARCWriter(fh, gzip=True)
                record = writer.create_warc_record(
                    url,
                    "response",
                    payload=io.BytesIO(body_bytes),
                    length=len(body_bytes),
                    http_headers=http_headers,
                    warc_headers_dict={"WARC-Payload-Digest": f"sha256:{payload_sha256}"},
                )
                writer.write_record(record)
            self.db.execute(
                """INSERT INTO warc_records(
                    url_norm, url, status, warc_file, file_offset, payload_sha256, byte_len, headers_json, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    norm,
                    url,
                    int(status),
                    str(warc_path),
                    int(offset),
                    payload_sha256,
                    len(body_bytes),
                    json.dumps(dict(clean_headers), ensure_ascii=False),
                    now,
                ),
            )
        return {
            "ok": True,
            "url": url,
            "url_norm": norm,
            "status": int(status),
            "warc_file": str(warc_path),
            "file_offset": int(offset),
            "payload_sha256": payload_sha256,
            "byte_len": len(body_bytes),
            "archived_at": now,
        }

    def replay(self, url: str) -> dict[str, Any] | None:
        """Deterministically replay the latest archived response for `url` with zero network I/O."""
        from warcio.archiveiterator import ArchiveIterator

        norm = normalize_url(url) or url
        with self._lock:
            row = self.db.execute(
                """SELECT url, status, warc_file, file_offset, payload_sha256, headers_json, archived_at
                   FROM warc_records
                   WHERE url_norm = ?
                   ORDER BY archived_at DESC, id DESC
                   LIMIT 1""",
                (norm,),
            ).fetchone()
        if not row:
            return None
        orig_url, status, warc_file, offset, expected_sha, headers_json, archived_at = row
        wf = Path(warc_file)
        if not wf.is_file():
            return None
        with open(wf, "rb") as fh:
            fh.seek(int(offset))
            for record in ArchiveIterator(fh):
                if record.rec_type == "response":
                    body_bytes = record.content_stream().read()
                    actual_sha = hashlib.sha256(body_bytes).hexdigest()
                    return {
                        "ok": actual_sha == expected_sha,
                        "url": orig_url,
                        "url_norm": norm,
                        "status": int(status),
                        "headers": json.loads(headers_json or "{}"),
                        "body_bytes": body_bytes,
                        "body_text": body_bytes.decode("utf-8", "replace"),
                        "payload_sha256": actual_sha,
                        "verified_digest": actual_sha == expected_sha,
                        "warc_file": str(wf),
                        "file_offset": int(offset),
                        "archived_at": float(archived_at),
                    }
        return None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            cnt = self.db.execute("SELECT COUNT(*) FROM warc_records").fetchone()[0]
            uniq = self.db.execute("SELECT COUNT(DISTINCT url_norm) FROM warc_records").fetchone()[0]
        return {"root": str(self.root), "records": int(cnt), "unique_urls": int(uniq)}

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(sqlite3.Error, OSError):
                self.db.close()


def get_warc_store(warc_dir: str | Path | None = None) -> WarcArchiveStore:
    root = str(default_warc_dir(warc_dir).resolve())
    with _LOCK:
        st = _STORES.get(root)
        if st is None:
            st = WarcArchiveStore(root)
            _STORES[root] = st
        return st
