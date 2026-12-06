"""Official RFC 9111 HTTP cache (`hishel` BSD-3), RFC 9309 `robots.txt` (`protego` BSD-3), domain affinity, and zero-token change watch."""

from __future__ import annotations

import atexit
import contextlib
import difflib
import hashlib
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from hishel import CacheOptions, Headers, Request, Response, SqliteStorage
from hishel._sync_rfc import handle_request_with_rfc
from protego import Protego

from wsc.config import STATE_DIR, is_module_enabled

_LOCK = threading.RLock()
_CONNS: dict[str, sqlite3.Connection] = {}
_HISHEL_STORES: dict[str, SqliteStorage] = {}
_ROBOTS_CACHE: dict[str, tuple[float, Protego | None]] = {}
_AFFINITY_TTL = 86400.0
_ROBOTS_TTL = 3600.0


def _db_path(custom: str | Path | None = None) -> Path:
    return Path(custom) if custom else (STATE_DIR / "wsc_cache.db")


def _hishel_storage(custom: str | Path | None = None, *, default_ttl: float = 300.0) -> SqliteStorage:
    p = Path(custom) if custom else (STATE_DIR / "hishel_rfc9111.db")
    key = str(p.resolve())
    with _LOCK:
        st = _HISHEL_STORES.get(key)
        if st is None:
            p.parent.mkdir(parents=True, exist_ok=True)
            st = SqliteStorage(database_path=p, default_ttl=default_ttl, max_size=256 * 1024 * 1024)
            _HISHEL_STORES[key] = st
        return st


def _connect(path: Path) -> sqlite3.Connection:
    key = str(path.resolve())
    with _LOCK:
        conn = _CONNS.get(key)
        if conn is not None:
            return conn
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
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
                last_markdown TEXT,
                checked_at REAL
            );
            """
        )
        conn.commit()
        _CONNS[key] = conn
        return conn


def close_all() -> None:
    with _LOCK:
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
    """Execute HTTP GET through official `hishel` 2.x Sans-IO RFC 9111 state machine (`Vary`, `Cache-Control`, `ETag`/`304`)."""
    storage = _hishel_storage(db_path, default_ttl=ttl)
    req = Request(method="GET", url=url, headers=Headers(headers))

    def _adapter(hreq: Request) -> Response:
        req_hdrs = {str(k): str(v) for k, v in hreq.headers.items()}
        status, resp_hdrs, body = send_raw(req_hdrs)
        clean_hdrs = {str(k).lower(): str(v) for k, v in resp_hdrs.items()}
        # Respect Cloudflare Content-Signal / X-Robots-Tag no-store directives by preventing RFC 9111 storage
        sig = clean_hdrs.get("content-signal", "").lower()
        robots = clean_hdrs.get("x-robots-tag", "").lower()
        if any(t in robots for t in ("noindex", "noarchive", "noai", "noimageai")) or "ai-input=no" in sig or "use=immediate" in sig:
            clean_hdrs["cache-control"] = "no-store"
        elif "cache-control" not in clean_hdrs and "expires" not in clean_hdrs and 200 <= status < 300:
            clean_hdrs["cache-control"] = f"public, max-age={int(max(10.0, ttl))}"
        return Response(status_code=int(status), headers=Headers(clean_hdrs), stream=iter([body]))

    with _LOCK:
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
    """Check RFC 9309 `robots.txt` via Scrapy's official `protego` parser (with 1h per-origin cache)."""
    sp = urllib.parse.urlsplit(url)
    origin = f"{sp.scheme}://{sp.netloc}"
    now = time.time()
    with _LOCK:
        cached = _ROBOTS_CACHE.get(origin)
        if cached and (now - cached[0]) < _ROBOTS_TTL:
            rp = cached[1]
        else:
            rp = None
            try:
                raw = fetch_text(f"{origin}/robots.txt")
                if raw:
                    rp = Protego.parse(raw)
            except Exception:
                rp = None
            _ROBOTS_CACHE[origin] = (now, rp)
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
        with _LOCK:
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
    try:
        conn = _connect(_db_path(db_path))
        with _LOCK:
            conn.execute(
                "INSERT OR REPLACE INTO domain_affinity(domain, engine, updated_at) VALUES (?, ?, ?)",
                (dom, engine, time.time()),
            )
            conn.commit()
    except Exception:
        pass


def watch_add(url: str, *, label: str = "", db_path: str | Path | None = None) -> dict[str, Any]:
    conn = _connect(_db_path(db_path))
    with _LOCK:
        conn.execute(
            """INSERT INTO watches(url, label, etag, last_modified, content_sha, last_markdown, checked_at)
               VALUES (?, ?, '', '', '', '', 0.0)
               ON CONFLICT(url) DO UPDATE SET label = COALESCE(NULLIF(excluded.label, ''), watches.label)""",
            (url, label or domain_of(url)),
        )
        conn.commit()
    return {"ok": True, "url": url, "label": label or domain_of(url)}


def watch_list(*, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    conn = _connect(_db_path(db_path))
    with _LOCK:
        rows = conn.execute("SELECT url, label, content_sha, checked_at FROM watches ORDER BY url").fetchall()
    return [{"url": r[0], "label": r[1], "content_sha": r[2], "checked_at": r[3]} for r in rows]


def watch_update(
    url: str,
    *,
    markdown: str,
    etag: str = "",
    last_modified: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compare new Markdown against stored snapshot (zero LLM tokens, Firecrawl changeTracking states: `new`|`same`|`changed`)."""
    conn = _connect(_db_path(db_path))
    new_sha = hashlib.sha256((markdown or "").encode("utf-8")).hexdigest()[:16]
    with _LOCK:
        row = conn.execute("SELECT content_sha, last_markdown, label FROM watches WHERE url = ?", (url,)).fetchone()
        old_sha, old_md, label = (row[0], row[1], row[2]) if row else ("", "", domain_of(url))
        changed = bool(old_sha and old_sha != new_sha)
        status = "new" if not old_sha else ("changed" if changed else "same")
        diff_lines = (
            list(difflib.unified_diff((old_md or "").splitlines(), (markdown or "").splitlines(), lineterm="", n=2))[:40]
            if changed
            else []
        )
        conn.execute(
            """INSERT OR REPLACE INTO watches(url, label, etag, last_modified, content_sha, last_markdown, checked_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (url, label, etag, last_modified, new_sha, (markdown or "")[:64000], time.time()),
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
        "diff_preview": "\n".join(diff_lines),
    }
