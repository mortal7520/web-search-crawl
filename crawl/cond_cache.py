"""ETag / Last-Modified conditional HTTP cache with SHA-256 & 64-bit SimHash diffing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from core.env import STATE_DIR
from .models import Page, normalize_url

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}

_IMMUTABLE_HOST_HINTS = ("arxiv.org", "docs.", "developer.", "rfc-editor.org", "w3.org", "pypi.org", "github.com")
_VOLATILE_PATH_HINTS = ("/news", "/search", "/trending", "/hot", "/latest", "/feed", "/live")


try:
    import xxhash as _xxhash
except Exception:
    _xxhash = None  # type: ignore[assignment]

_BYTE_BIT_WEIGHTS: tuple[tuple[int, ...], ...] = tuple(
    tuple(1 if ((b >> bit) & 1) else -1 for bit in range(8)) for b in range(256)
)


def xxh3_64_hex(text: str | bytes) -> str:
    """Compute ultra-fast 64-bit XXH3 hex digest (falls back to blake2b if xxhash missing)."""
    raw = text.encode("utf-8", "ignore") if isinstance(text, str) else bytes(text)
    if _xxhash is not None:
        return _xxhash.xxh3_64_hexdigest(raw)
    return hashlib.blake2b(raw, digest_size=8).hexdigest()


def _hash64_tokens(tokens: list[str]) -> list[int]:
    if _xxhash is not None:
        fn = _xxhash.xxh3_64_intdigest
        return [fn(t.encode("utf-8")) for t in tokens]
    return [int.from_bytes(hashlib.blake2b(t.encode("utf-8"), digest_size=8).digest(), "big") for t in tokens]


def simhash64(text: str) -> str:
    """Compute a deterministic 64-bit CJK-aware SimHash hex digest accelerated via XXH3 + byte lookup."""
    s = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not s:
        return "0" * 16
    tokens = re.findall(r"[a-z0-9_]{2,}", s)
    cjk_chars = [ch for ch in s if "\u4e00" <= ch <= "\u9fff"]
    if len(cjk_chars) >= 2:
        tokens.extend(cjk_chars[i] + cjk_chars[i + 1] for i in range(len(cjk_chars) - 1))
    elif cjk_chars:
        tokens.extend(cjk_chars)
    if not tokens:
        tokens = [s[:64]]

    # Deduplicate weighted counts to cut redundant hashing on repetitive pages
    counts: dict[str, int] = {}
    for tok in tokens[:4000]:
        counts[tok] = counts.get(tok, 0) + 1

    byte_hist = [[0] * 256 for _ in range(8)]
    if _xxhash is not None:
        fn = _xxhash.xxh3_64_intdigest
        for tok, w in counts.items():
            h = fn(tok.encode("utf-8"))
            byte_hist[0][h & 0xFF] += w
            byte_hist[1][(h >> 8) & 0xFF] += w
            byte_hist[2][(h >> 16) & 0xFF] += w
            byte_hist[3][(h >> 24) & 0xFF] += w
            byte_hist[4][(h >> 32) & 0xFF] += w
            byte_hist[5][(h >> 40) & 0xFF] += w
            byte_hist[6][(h >> 48) & 0xFF] += w
            byte_hist[7][(h >> 56) & 0xFF] += w
    else:
        for tok, w in counts.items():
            d = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            for bi in range(8):
                byte_hist[bi][d[7 - bi]] += w

    out = 0
    weights_tbl = _BYTE_BIT_WEIGHTS
    for bi in range(8):
        hist = byte_hist[bi]
        acc0 = acc1 = acc2 = acc3 = acc4 = acc5 = acc6 = acc7 = 0
        for bval, cnt in enumerate(hist):
            if cnt:
                w = weights_tbl[bval]
                acc0 += cnt * w[0]
                acc1 += cnt * w[1]
                acc2 += cnt * w[2]
                acc3 += cnt * w[3]
                acc4 += cnt * w[4]
                acc5 += cnt * w[5]
                acc6 += cnt * w[6]
                acc7 += cnt * w[7]
        base = bi * 8
        for off, acc in enumerate((acc0, acc1, acc2, acc3, acc4, acc5, acc6, acc7)):
            if acc >= 0:
                out |= 1 << (base + off)
    return f"{out:016x}"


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


def _connect(path: Path) -> sqlite3.Connection:
    key = str(path.resolve())
    with _LOCK:
        conn = _CONNS.get(key)
        if conn is not None:
            return conn
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS cond_cache (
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
        )
        _CONNS[key] = conn
        return conn


def close_connections() -> None:
    with _LOCK:
        for conn in list(_CONNS.values()):
            try:
                conn.close()
            except Exception:
                pass
        _CONNS.clear()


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
            "cache_hits": int(row[14] or 0) + 1,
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
                """SELECT url_norm, etag, last_modified, sha256, simhash64, status,
                          engine, title, markdown, text, links_json, content_type,
                          fetched_at, ttl_sec, hits
                   FROM cond_cache WHERE url_norm = ?""",
                (norm,),
            ).fetchone()
            if not row:
                return None
            fetched_at = float(row[12] or 0.0)
            ttl_sec = float(row[13] or 0.0)
            fresh = (cur_now - fetched_at) <= ttl_sec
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
        with _LOCK:
            row = conn.execute(
                """SELECT url_norm, etag, last_modified, sha256, simhash64, status,
                          engine, title, markdown, text, links_json, content_type,
                          fetched_at, ttl_sec, hits
                   FROM cond_cache WHERE url_norm = ?""",
                (norm,),
            ).fetchone()
            if not row:
                return None
            new_etag = etag if etag else row[1]
            new_lm = last_modified if last_modified else row[2]
            new_ttl = float(ttl_sec if ttl_sec is not None else (row[13] or adaptive_ttl_for_url(norm)))
            conn.execute(
                """UPDATE cond_cache
                   SET etag = ?, last_modified = ?, fetched_at = ?, ttl_sec = ?, hits = hits + 1
                   WHERE url_norm = ?""",
                (new_etag, new_lm, cur_now, new_ttl, norm),
            )
        page = _row_to_page(row, norm, "304_not_modified")
        page.meta["etag"] = new_etag
        page.meta["last_modified"] = new_lm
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
    if not is_enabled(db_path) or not page.ok():
        return res
    norm = normalize_url(page.url) or page.url
    eff_ttl = float(ttl_sec if ttl_sec is not None else adaptive_ttl_for_url(norm))
    cur_now = float(time.time() if now is None else now)
    try:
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
    except Exception:
        pass
    return res
