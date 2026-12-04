"""ETag / Last-Modified conditional HTTP cache with SHA-256 & 64-bit SimHash diffing."""

from __future__ import annotations

from collections import Counter
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from itertools import islice, pairwise
from pathlib import Path
from typing import Any

from core.env import STATE_DIR
from core.sqlite_util import close_owner, connect_wal
from .models import Page, normalize_url

_LOCK = threading.RLock()

_IMMUTABLE_HOST_HINTS = ("arxiv.org", "docs.", "developer.", "rfc-editor.org", "w3.org", "pypi.org", "github.com")
_VOLATILE_PATH_HINTS = ("/news", "/search", "/trending", "/hot", "/latest", "/feed", "/live")


try:
    import xxhash as _xxhash
except Exception:
    _xxhash = None  # type: ignore[assignment]

# Store the eight one-bit votes of a byte in separate 16-bit counters.
# A page contributes at most 4,000 votes, so the counters cannot carry into each other.
_BYTE_VOTES = tuple(sum(((byte >> bit) & 1) << (16 * bit) for bit in range(8)) for byte in range(256))


def xxh3_64_hex(text: str | bytes) -> str:
    """Compute ultra-fast 64-bit XXH3 hex digest (falls back to blake2b if xxhash missing)."""
    raw = text.encode("utf-8", "ignore") if isinstance(text, str) else bytes(text)
    if _xxhash is not None:
        return _xxhash.xxh3_64_hexdigest(raw)
    return hashlib.blake2b(raw, digest_size=8).hexdigest()


def simhash64(text: str) -> str:
    """Fingerprint the first 4,000 word tokens and CJK bigrams, with ties rounded to one."""
    s = (text or "").lower()
    counts = Counter(m[0] for m in islice(re.finditer(r"[a-z0-9_]{2,}", s), 4000))
    remaining = 4000 - counts.total()
    if remaining and not s.isascii():
        chars = [m[0] for m in islice(re.finditer(r"[\u4e00-\u9fff]", s), remaining + 1)]
        counts.update((a + b for a, b in pairwise(chars)) if len(chars) > 1 else chars)
    if not counts:
        fallback = re.sub(r"\s+", " ", s).strip()[:64]
        if not fallback:
            return "0" * 16
        counts[fallback] = 1

    votes = [0] * 8
    for token, weight in counts.items():
        raw = token.encode("utf-8")
        digest = _xxhash.xxh3_64_digest(raw) if _xxhash else hashlib.blake2b(raw, digest_size=8).digest()
        for i, byte in enumerate(digest):
            votes[i] += _BYTE_VOTES[byte] * weight

    threshold = (counts.total() + 1) // 2
    result = bytearray()
    for packed in votes:
        byte = 0
        for bit in range(8):
            if ((packed >> (16 * bit)) & 0xffff) >= threshold:
                byte |= 1 << bit
        result.append(byte)
    return result.hex()


def simhash_distance(h1: str, h2: str) -> int:
    if not h1 or not h2:
        return 64
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 64


def adaptive_ttl_for_url(url: str) -> float:
    """Choose default TTL by URL stability class (news: 300s, docs/arxiv: 7d, general: 1h)."""
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    path = (p.path or "/").lower()
    if any(vh in path for vh in _VOLATILE_PATH_HINTS):
        return 300.0
    if any(ih in host for ih in _IMMUTABLE_HOST_HINTS) or "/docs/" in path or "/abs/" in path:
        return 7.0 * 86400.0
    return 3600.0


def is_enabled(db_path: str | Path | None = None) -> bool:
    if db_path is not None:
        return True
    if os.environ.get("WSC_COND_CACHE_DB"):
        return True
    if os.environ.get("WSC_COND_CACHE_DISABLE") in {"1", "true", "yes"}:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def get_cache_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_p = os.environ.get("WSC_COND_CACHE_DB")
    if env_p:
        return Path(env_p)
    return STATE_DIR / "cond_cache.db"


_COND_SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS cond_cache (
    url_norm TEXT PRIMARY KEY,
    etag TEXT DEFAULT '',
    last_modified TEXT DEFAULT '',
    sha256 TEXT DEFAULT '',
    simhash64 TEXT DEFAULT '',
    status INT DEFAULT 200,
    engine TEXT DEFAULT 'http',
    title TEXT DEFAULT '',
    markdown TEXT DEFAULT '',
    text TEXT DEFAULT '',
    links_json TEXT DEFAULT '[]',
    content_type TEXT DEFAULT '',
    fetched_at REAL NOT NULL,
    ttl_sec REAL NOT NULL,
    hits INT DEFAULT 0
)"""


_CACHE_COLUMNS = """url_norm, etag, last_modified, sha256, simhash64, status,
                    engine, title, markdown, text, links_json, content_type, fetched_at, ttl_sec, hits"""


def _connect(path: Path) -> sqlite3.Connection:
    return connect_wal(path, owner="cond_cache", init_sql=(_COND_SCHEMA_SQL,))


def close_connections() -> None:
    close_owner("cond_cache")


def _row_to_page(row: tuple, url_fallback: str, cache_kind: str) -> Page:
    try:
        links = json.loads(row[10] or "[]")
    except Exception:
        links = []
    return Page(
        url=row[0] or url_fallback,
        status=int(row[5] or 200),
        engine=str(row[6] or "http"),
        title=str(row[7] or ""),
        markdown=str(row[8] or ""),
        text=str(row[9] or ""),
        links=links if isinstance(links, list) else [],
        meta={
            "cache_hit": cache_kind,
            "etag": row[1] or "",
            "last_modified": row[2] or "",
            "sha256": row[3] or "",
            "simhash64": row[4] or "",
            "content_type": row[11] or "",
            "fetched_at": float(row[12] or 0.0),
            "cache_hits": int(row[14] or 0) + (cache_kind == "fresh_ttl"),
        },
        elapsed=0.0,
    )


def lookup(
    url: str,
    *,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return cached entry metadata & fresh Page (if within TTL) or conditional validators."""
    if not is_enabled(db_path):
        return None
    norm = normalize_url(url) or url
    path = get_cache_path(db_path)
    if not path.exists():
        return None
    try:
        cur_now = float(time.time() if now is None else now)
        conn = _connect(path)
        with _LOCK:
            row = conn.execute(
                f"SELECT {_CACHE_COLUMNS} FROM cond_cache WHERE url_norm = ?",
                (norm,),
            ).fetchone()
            if not row:
                return None
            fetched_at = float(row[12] or 0.0)
            ttl_sec = float(row[13] or 0.0)
            fresh = 0 <= cur_now - fetched_at < ttl_sec
            if fresh:
                conn.execute("UPDATE cond_cache SET hits = hits + 1 WHERE url_norm = ?", (norm,))
        return {
            "fresh": fresh,
            "etag": str(row[1] or ""),
            "last_modified": str(row[2] or ""),
            "sha256": str(row[3] or ""),
            "simhash64": str(row[4] or ""),
            "page": _row_to_page(row, norm, "fresh_ttl" if fresh else "stale_validator"),
        }
    except Exception:
        return None


def touch_not_modified(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    ttl_sec: float | None = None,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> Page | None:
    """Refresh TTL on HTTP 304 Not Modified and return hydrated Page."""
    if not is_enabled(db_path):
        return None
    norm = normalize_url(url) or url
    path = get_cache_path(db_path)
    if not path.exists():
        return None
    try:
        cur_now = float(time.time() if now is None else now)
        conn = _connect(path)
        with _LOCK, conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                """UPDATE cond_cache SET
                        etag = COALESCE(?, etag), last_modified = COALESCE(?, last_modified),
                        fetched_at = ?, ttl_sec = COALESCE(?, ttl_sec), hits = hits + 1
                    WHERE url_norm = ?""",
                (etag or None, last_modified or None, cur_now, ttl_sec, norm),
            )
            if not changed.rowcount:
                return None
            row = conn.execute(
                f"SELECT {_CACHE_COLUMNS} FROM cond_cache WHERE url_norm = ?", (norm,),
            ).fetchone()
        page = _row_to_page(row, norm, "304_not_modified")
        page.meta["content_changed"] = False
        return page
    except Exception:
        return None


def store(
    page: Page,
    *,
    etag: str = "",
    last_modified: str = "",
    ttl_sec: float | None = None,
    db_path: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Store a public successful Page with SHA-256 + SimHash change detection."""
    body_for_hash = page.markdown or page.text or ""
    digest = hashlib.sha256(body_for_hash.encode("utf-8", "ignore")).hexdigest()
    sh64 = simhash64(page.text or page.markdown or "")
    res = {"stored": False, "content_changed": True, "sha256": digest, "simhash64": sh64, "prev_sha256": ""}
    if not is_enabled(db_path) or not page.ok() or not page.content_signals.allow_persistent_storage:
        return res
    norm = normalize_url(page.url) or page.url
    eff_ttl = float(ttl_sec if ttl_sec is not None else adaptive_ttl_for_url(norm))
    cur_now = float(time.time() if now is None else now)
    with contextlib.suppress(Exception):
        conn = _connect(get_cache_path(db_path))
        with _LOCK:
            prev = conn.execute(
                "SELECT sha256, simhash64 FROM cond_cache WHERE url_norm = ?",
                (norm,),
            ).fetchone()
            if prev:
                res["prev_sha256"] = str(prev[0] or "")
                res["content_changed"] = (prev[0] != digest) and (simhash_distance(str(prev[1] or ""), sh64) > 2)
            conn.execute(
                """INSERT INTO cond_cache(
                    url_norm, etag, last_modified, sha256, simhash64, status,
                    engine, title, markdown, text, links_json, content_type,
                    fetched_at, ttl_sec, hits
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(url_norm) DO UPDATE SET
                    etag=excluded.etag,
                    last_modified=excluded.last_modified,
                    sha256=excluded.sha256,
                    simhash64=excluded.simhash64,
                    status=excluded.status,
                    engine=excluded.engine,
                    title=excluded.title,
                    markdown=excluded.markdown,
                    text=excluded.text,
                    links_json=excluded.links_json,
                    content_type=excluded.content_type,
                    fetched_at=excluded.fetched_at,
                    ttl_sec=excluded.ttl_sec""",
                (
                    norm,
                    str(etag or "")[:256],
                    str(last_modified or "")[:256],
                    digest,
                    sh64,
                    int(page.status or 200),
                    str(page.engine or "http")[:40],
                    str(page.title or "")[:300],
                    str(page.markdown or "")[:300000],
                    str(page.text or "")[:300000],
                    json.dumps(list(page.links or [])[:500], ensure_ascii=False),
                    str(page.meta.get("content_type") or "")[:120],
                    cur_now,
                    eff_ttl,
                ),
            )
        res["stored"] = True
    return res
