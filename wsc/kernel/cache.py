"""L0 RFC 9111 HTTP cache (`hishel` BSD-3, lock-free across network I/O), RFC 9309 `robots.txt` (`protego` BSD-3, per-origin single-flight), domain affinity, persistent search cache, and zero-token watch."""

from __future__ import annotations

import atexit
import contextlib
import difflib
import hashlib
import json
import sqlite3
import threading
import time
import urllib.parse
import weakref
from pathlib import Path
from typing import Any, Callable

from hishel import CacheOptions, Headers, Request, Response, SqliteStorage
from hishel._sync_rfc import handle_request_with_rfc
from protego import Protego

from wsc.kernel.config import STATE_DIR, file_lock, native_sqlite_dir, sqlite_journal_mode
from wsc.kernel.registry import is_module_enabled


class _WeakLock:
    """Weakref-capable wrapper around `threading.Lock` so idle per-origin locks are reclaimed by GC."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self) -> bool:
        return self._lock.acquire()

    def __exit__(self, *args: Any) -> None:
        self._lock.release()


_STATE_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}
_HISHEL_STORES: dict[str, SqliteStorage] = {}
_ROBOTS_CACHE: dict[str, tuple[float, Protego | None]] = {}
_ROBOTS_ORIGIN_LOCKS: weakref.WeakValueDictionary[str, _WeakLock] = weakref.WeakValueDictionary()
_AFFINITY_TTL = 86400.0
_ROBOTS_TTL = 3600.0


def _db_path(custom: str | Path | None = None) -> Path:
    return Path(custom) if custom else (STATE_DIR / "wsc_cache.db")


def _hishel_storage(custom: str | Path | None = None, *, default_ttl: float = 300.0) -> SqliteStorage:
    p = Path(custom) if custom else (native_sqlite_dir(STATE_DIR) / "hishel_rfc9111.db")
    key = str(p.resolve())
    with _STATE_LOCK:
        st = _HISHEL_STORES.get(key)
        if st is None:
            p.parent.mkdir(parents=True, exist_ok=True)
            st = SqliteStorage(database_path=p, default_ttl=default_ttl, max_size=256 * 1024 * 1024)
            _HISHEL_STORES[key] = st
        return st


def _connect(path: Path) -> sqlite3.Connection:
    key = str(path.resolve())
    with _STATE_LOCK:
        conn = _CONNS.get(key)
        if conn is not None:
            return conn
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
        conn.execute(f"PRAGMA journal_mode={sqlite_journal_mode(path)}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        with file_lock(path.with_suffix(".migrate.lock"), timeout=10.0):
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS domain_affinity (
                    domain TEXT PRIMARY KEY,
                    engine TEXT,
                    updated_at REAL
                );
                CREATE TABLE IF NOT EXISTS watches (
                    url TEXT PRIMARY KEY,
                    label TEXT,
                    etag TEXT,
                    last_modified TEXT,
                    content_sha TEXT,
                    archive_ref TEXT DEFAULT '',
                    last_preview TEXT DEFAULT '',
                    checked_at REAL
                );
                CREATE TABLE IF NOT EXISTS search_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(watches)").fetchall()}
            for col_name, col_ddl in (("archive_ref", "TEXT DEFAULT ''"), ("last_preview", "TEXT DEFAULT ''")):
                if col_name not in cols:
                    try:
                        conn.execute(f"ALTER TABLE watches ADD COLUMN {col_name} {col_ddl}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
            conn.commit()
        _CONNS[key] = conn
        return conn


def close_all() -> None:
    with _STATE_LOCK:
        for st in list(_HISHEL_STORES.values()):
            with contextlib.suppress(Exception):
                st.close()
        _HISHEL_STORES.clear()
        for c in list(_CONNS.values()):
            with contextlib.suppress(Exception):
                c.close()
        _CONNS.clear()


atexit.register(close_all)


def domain_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").strip("[]").lower()


def cached_http_get(
    url: str,
    *,
    headers: dict[str, str],
    send_raw: Callable[[dict[str, str]], tuple[int, dict[str, str], bytes]],
    db_path: str | Path | None = None,
    ttl: float = 300.0,
) -> tuple[int, dict[str, str], bytes, dict[str, Any]]:
    """Execute HTTP GET via `hishel` 2.x RFC 9111 state machine WITHOUT holding any global lock over network I/O."""
    storage = _hishel_storage(db_path, default_ttl=ttl)
    req = Request(method="GET", url=url, headers=Headers(headers))

    def _adapter(hreq: Request) -> Response:
        req_hdrs = {str(k): str(v) for k, v in hreq.headers.items()}
        status, resp_hdrs, body = send_raw(req_hdrs)
        clean_hdrs = {str(k).lower(): str(v) for k, v in resp_hdrs.items()}
        sig = clean_hdrs.get("content-signal", "").lower()
        robots = clean_hdrs.get("x-robots-tag", "").lower()
        if any(t in robots for t in ("noindex", "noarchive", "noai", "noimageai")) or "ai-input=no" in sig or "use=immediate" in sig:
            clean_hdrs["cache-control"] = "no-store"
        elif "cache-control" not in clean_hdrs and "expires" not in clean_hdrs and 200 <= status < 300:
            clean_hdrs["cache-control"] = f"public, max-age={int(max(10.0, ttl))}"
        return Response(status_code=int(status), headers=Headers(clean_hdrs), stream=iter([body]))

    # `hishel.SqliteStorage` manages its own SQLite thread lock; never wrap blocking network I/O in a process-wide lock.
    resp, status_meta = handle_request_with_rfc(req, _adapter, storage, url, CacheOptions(), ttl=ttl)
    body_bytes = b"".join(resp.stream or [])
    resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
    cache_info = {
        "cache_backend": "hishel_rfc9111",
        "cache_hit": bool(status_meta.get("from_cache")) if isinstance(status_meta, dict) else False,
        "revalidated_304": bool(status_meta.get("revalidated")) if isinstance(status_meta, dict) else False,
        "stored": bool(status_meta.get("stored")) if isinstance(status_meta, dict) else False,
    }
    return int(resp.status_code), resp_headers, body_bytes, cache_info


def check_robots_txt(
    url: str,
    fetch_text: Callable[[str], str],
    *,
    user_agent: str = "WebSearchCrawl",
) -> dict[str, Any]:
    """Check RFC 9309 `robots.txt` via Scrapy `protego` using per-origin single-flight locking (never blocks other origins)."""
    sp = urllib.parse.urlsplit(url)
    origin = f"{sp.scheme}://{sp.netloc}"
    now = time.time()
    with _STATE_LOCK:
        cached = _ROBOTS_CACHE.get(origin)
        if cached and (now - cached[0]) < _ROBOTS_TTL:
            rp = cached[1]
            origin_lock = None
        else:
            origin_lock = _ROBOTS_ORIGIN_LOCKS.get(origin)
            if origin_lock is None:
                origin_lock = _WeakLock()
                _ROBOTS_ORIGIN_LOCKS[origin] = origin_lock
            rp = None

    if origin_lock is not None:
        with origin_lock:
            with _STATE_LOCK:
                cached2 = _ROBOTS_CACHE.get(origin)
            if cached2 and (time.time() - cached2[0]) < _ROBOTS_TTL:
                rp = cached2[1]
            else:
                try:
                    raw = fetch_text(f"{origin}/robots.txt")
                    if raw is None:
                        # RFC 9309 §2.3.1.4: unreachable / 5xx => complete disallow
                        rp = Protego.parse("User-agent: *\nDisallow: /\n")
                    else:
                        rp = Protego.parse(raw) if raw else None
                except Exception:
                    rp = Protego.parse("User-agent: *\nDisallow: /\n")
                with _STATE_LOCK:
                    if len(_ROBOTS_CACHE) > 512:
                        _ROBOTS_CACHE.clear()
                    _ROBOTS_CACHE[origin] = (time.time(), rp)

    if rp is None:
        return {"allowed": True, "crawl_delay": None, "sitemaps": [], "parser": "protego"}
    return {
        "allowed": bool(rp.can_fetch(url, user_agent)),
        "crawl_delay": rp.crawl_delay(user_agent),
        "sitemaps": list(rp.sitemaps)[:10],
        "parser": "protego",
    }


def get_preferred_engine(url: str, *, db_path: str | Path | None = None) -> str | None:
    if not is_module_enabled("cache_watch"):
        return None
    dom = domain_of(url)
    if not dom:
        return None
    try:
        conn = _connect(_db_path(db_path))
        with _STATE_LOCK:
            row = conn.execute("SELECT engine, updated_at FROM domain_affinity WHERE domain = ?", (dom,)).fetchone()
        if row and (time.time() - float(row[1] or 0.0)) < _AFFINITY_TTL:
            return str(row[0] or "") or None
    except Exception:
        pass
    return None


def record_domain_affinity(url: str, engine: str, *, db_path: str | Path | None = None) -> None:
    if not is_module_enabled("cache_watch"):
        return
    dom = domain_of(url)
    if not dom or not engine:
        return
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect(_db_path(db_path))
        with _STATE_LOCK:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO domain_affinity(domain, engine, updated_at) VALUES (?, ?, ?)",
                    (dom, engine, time.time()),
                )
    except Exception:
        if conn is not None:
            with _STATE_LOCK, contextlib.suppress(Exception):
                conn.rollback()


def get_search_cache(
    cache_key: str,
    *,
    max_age: float | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    if not is_module_enabled("cache_watch"):
        return None
    try:
        conn = _connect(_db_path(db_path))
        with _STATE_LOCK:
            row = conn.execute(
                "SELECT payload_json, expires_at, updated_at FROM search_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        now = time.time()
        if row and float(row[1]) > now:
            if max_age is not None and (now - float(row[2] or 0.0)) > float(max_age):
                return None
            obj = json.loads(row[0])
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return None


def set_search_cache(cache_key: str, payload: dict[str, Any], *, ttl: float = 120.0, db_path: str | Path | None = None) -> None:
    if not is_module_enabled("cache_watch") or ttl <= 0:
        return
    now = time.time()
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect(_db_path(db_path))
        raw = json.dumps(payload, ensure_ascii=False)
        with _STATE_LOCK:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO search_cache(cache_key, payload_json, expires_at, updated_at) VALUES (?, ?, ?, ?)",
                    (cache_key, raw, now + float(ttl), now),
                )
                conn.execute("DELETE FROM search_cache WHERE expires_at < ?", (now - 60.0,))
    except Exception:
        if conn is not None:
            with _STATE_LOCK, contextlib.suppress(Exception):
                conn.rollback()


def watch_add(url: str, *, label: str = "", db_path: str | Path | None = None) -> dict[str, Any]:
    conn = _connect(_db_path(db_path))
    explicit_label = (label or "").strip()
    insert_label = explicit_label or domain_of(url)
    with _STATE_LOCK:
        with conn:
            conn.execute(
                """INSERT INTO watches(url, label, etag, last_modified, content_sha, archive_ref, last_preview, checked_at)
                   VALUES (?, ?, '', '', '', '', '', 0.0)
                   ON CONFLICT(url) DO UPDATE SET label = CASE WHEN ? != '' THEN ? ELSE watches.label END""",
                (url, insert_label, explicit_label, explicit_label),
            )
        row = conn.execute("SELECT label FROM watches WHERE url = ?", (url,)).fetchone()
        persisted_label = str(row[0]) if row else insert_label
    return {"ok": True, "url": url, "label": persisted_label}


def watch_touch_304(url: str, *, etag: str = "", last_modified: str = "", db_path: str | Path | None = None) -> None:
    """Refresh `checked_at` and validators on HTTP 304 without clobbering stored digest or archive ref."""
    conn = _connect(_db_path(db_path))
    with _STATE_LOCK:
        with conn:
            conn.execute(
                """UPDATE watches
                   SET checked_at = ?,
                       etag = CASE WHEN ? != '' THEN ? ELSE etag END,
                       last_modified = CASE WHEN ? != '' THEN ? ELSE last_modified END
                   WHERE url = ?""",
                (time.time(), etag, etag, last_modified, last_modified, url),
            )


def watch_list(*, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    conn = _connect(_db_path(db_path))
    with _STATE_LOCK:
        rows = conn.execute("SELECT url, label, content_sha, archive_ref, checked_at FROM watches ORDER BY url").fetchall()
    return [{"url": r[0], "label": r[1], "content_sha": r[2], "archive_ref": r[3], "checked_at": r[4]} for r in rows]


def watch_update(
    url: str,
    *,
    markdown: str,
    etag: str = "",
    last_modified: str = "",
    archive_ref: str = "",
    resolve_archive: Callable[[str], str] | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compare new Markdown against stored snapshot (zero LLM tokens, single-truth archive ref when provided)."""
    conn = _connect(_db_path(db_path))
    new_sha = hashlib.sha256((markdown or "").encode("utf-8")).hexdigest()[:16]
    with _STATE_LOCK:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(watches)").fetchall()}
        has_legacy = "last_markdown" in cols
        if has_legacy:
            row = conn.execute("SELECT content_sha, archive_ref, last_preview, last_markdown, label FROM watches WHERE url = ?", (url,)).fetchone()
            old_sha, old_ref, old_prev, old_leg, label = (row[0], row[1], row[2], row[3], row[4]) if row else ("", "", "", "", domain_of(url))
            old_md = (resolve_archive(old_ref) if (old_ref and resolve_archive) else "") or old_prev or old_leg or ""
        else:
            row = conn.execute("SELECT content_sha, archive_ref, last_preview, label FROM watches WHERE url = ?", (url,)).fetchone()
            old_sha, old_ref, old_prev, label = (row[0], row[1], row[2], row[3]) if row else ("", "", "", domain_of(url))
            old_md = (resolve_archive(old_ref) if (old_ref and resolve_archive) else "") or old_prev or ""

        changed = bool(old_sha and old_sha != new_sha)
        status = "new" if not old_sha else ("changed" if changed else "same")
        diff_lines = (
            list(difflib.unified_diff(old_md.splitlines(), (markdown or "").splitlines(), lineterm="", n=2))[:40]
            if changed
            else []
        )
        stored_preview = "" if archive_ref else (markdown or "")[:8000]
        if has_legacy:
            conn.execute(
                """INSERT OR REPLACE INTO watches(url, label, etag, last_modified, content_sha, archive_ref, last_preview, last_markdown, checked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (url, label, etag, last_modified, new_sha, archive_ref, stored_preview, time.time()),
            )
        else:
            conn.execute(
                """INSERT OR REPLACE INTO watches(url, label, etag, last_modified, content_sha, archive_ref, last_preview, checked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (url, label, etag, last_modified, new_sha, archive_ref, stored_preview, time.time()),
            )
        conn.commit()
    return {
        "url": url,
        "label": label,
        "change_status": status,
        "initial": status == "new",
        "changed": changed,
        "old_sha": old_sha,
        "new_sha": new_sha,
        "archive_ref": archive_ref,
        "diff_preview": "\n".join(diff_lines),
    }
