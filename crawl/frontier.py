"""SQLite WAL frontier (with lease recovery & locking) and SSRF-safe Protego robots.txt guard."""

from __future__ import annotations

import contextlib
import random
import re
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path

from core.net_guard import NetGuardError
from .cond_cache import simhash64, simhash_distance
from .models import UA_DEFAULT, domain_of


def _bandit_mod():
    with contextlib.suppress(Exception):
        from wsc.registry import get_registry

        return get_registry().get_capsule_module("bandit_frontier")
    return None

_TRAP_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|avif|svg|ico|css|js|mjs|woff2?|ttf|eot|otf|zip|tar|gz|bz2|7z|rar|exe|dmg|iso|mp3|mp4|wav|avi|mov|mkv)(?:$|\?)",
    re.I,
)
_TRAP_QUERY_KEY_RE = re.compile(
    r"^(?:sort|order|filter|facet|replytocom|sessionid|phpsessid|jsessionid|sid|share|print|action|redirect_to|utm_[a-z]+)$",
    re.I,
)
_TRAP_PATH_RE = re.compile(
    r"(?:/wp-(?:login|admin)|/cgi-bin/|/cart(?:/|$)|/checkout(?:/|$)|/logout(?:/|$)|/calendar/\d{4}/\d{1,2})",
    re.I,
)
_DOC_BOOST_RE = re.compile(r"(?:^|/)(?:docs?|guide|reference|manual|api|spec|rfc|tutorial|readme)(?:/|$)", re.I)


def is_url_trap(url: str) -> bool:
    """Detect common crawler traps (faceted search, infinite calendars, repeating segments, static binaries)."""
    raw = (url or "").strip()
    if not raw or len(raw) > 380:
        return True
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return True
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return True

    path = parsed.path or "/"
    if _TRAP_EXT_RE.search(path) or _TRAP_PATH_RE.search(path):
        return True

    segments = [seg.lower() for seg in path.split("/") if seg]
    if len(segments) > 12:
        return True
    if segments:
        counts: dict[str, int] = {}
        for seg in segments:
            counts[seg] = counts.get(seg, 0) + 1
            if counts[seg] >= 3:
                return True
        for i in range(len(segments) - 3):
            if segments[i] == segments[i + 2] and segments[i + 1] == segments[i + 3]:
                return True

    if parsed.query:
        params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if len(params) > 6:
            return True
        for k, _ in params:
            if _TRAP_QUERY_KEY_RE.match(k.strip()):
                return True
    return False


def _score_tokens(text: str) -> list[str]:
    low = (text or "").lower()
    toks = re.findall(r"[a-z0-9]{2,}", low)
    cjk = [c for c in low if "\u4e00" <= c <= "\u9fff"]
    if len(cjk) >= 2:
        toks.extend(cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1))
    elif cjk:
        toks.extend(cjk)
    return list(dict.fromkeys(toks))


def score_url(
    url: str,
    *,
    anchor_text: str = "",
    query: str | None = None,
    depth: int = 0,
) -> float:
    """Best-First crawl priority heuristic combining depth, doc structure, and query match."""
    score = 10.0 - 2.0 * min(6, max(0, int(depth)))
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return score
    path = (parsed.path or "/").lower()

    if path.endswith("/llms.txt") or path.endswith("/llms-full.txt"):
        score += 12.0
    elif _DOC_BOOST_RE.search(path):
        score += 2.5
    elif "/blog" in path or "/article" in path or "/post" in path or "/research" in path:
        score += 1.0

    if parsed.query:
        params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        score -= min(4.0, 0.8 * len(params))
        for k, _ in params:
            if k.lower() in ("page", "p", "offset", "start"):
                score -= 2.0

    if query:
        hay = f"{path} {(parsed.query or '').lower()} {(anchor_text or '').lower()}"
        q_toks = _score_tokens(query)
        matched = sum(1 for t in q_toks if t in hay)
        score += min(10.0, 2.5 * matched)

    return round(score, 4)


class Frontier:
    def __init__(self, path: Path, *, lease_sec: float = 300.0):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(
            str(path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS urls(
                   url TEXT PRIMARY KEY, depth INT, status TEXT, engine TEXT,
                   title TEXT, sha TEXT, err TEXT, ts REAL,
                   started_at REAL, attempts INT DEFAULT 0,
                   host TEXT DEFAULT '', priority REAL DEFAULT 0.0,
                   simhash TEXT DEFAULT '', next_allowed_at REAL DEFAULT 0.0)"""
        )
        # Upgrade existing DB schemas seamlessly.
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(urls)").fetchall()}
        migrations = (
            ("started_at", "ALTER TABLE urls ADD COLUMN started_at REAL"),
            ("attempts", "ALTER TABLE urls ADD COLUMN attempts INT DEFAULT 0"),
            ("host", "ALTER TABLE urls ADD COLUMN host TEXT DEFAULT ''"),
            ("priority", "ALTER TABLE urls ADD COLUMN priority REAL DEFAULT 0.0"),
            ("simhash", "ALTER TABLE urls ADD COLUMN simhash TEXT DEFAULT ''"),
            ("next_allowed_at", "ALTER TABLE urls ADD COLUMN next_allowed_at REAL DEFAULT 0.0"),
        )
        for col, stmt in migrations:
            if col not in cols:
                self.db.execute(stmt)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS host_politeness(
                   host TEXT PRIMARY KEY,
                   next_allowed_at REAL DEFAULT 0.0,
                   delay_sec REAL DEFAULT 0.0,
                   consecutive_429 INT DEFAULT 0)"""
        )
        self.db.execute(
            """CREATE INDEX IF NOT EXISTS idx_urls_pending
               ON urls(status, priority DESC, depth ASC, ts ASC)"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS pages(
                   url TEXT PRIMARY KEY, md_path TEXT, sha TEXT, bytes INT, ts REAL)"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS meta(
                   key TEXT PRIMARY KEY, val INT)"""
        )
        bf = _bandit_mod()
        if bf is not None:
            bf.init_pigeonhole_schema(self.db)
        self.reclaim_stale(lease_sec=lease_sec)

    def reclaim_stale(self, *, lease_sec: float = 300.0) -> int:
        cutoff = time.time() - max(1.0, float(lease_sec))
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                cur = self.db.execute(
                    "UPDATE urls SET status='pending', err='reclaimed_stale_lease' "
                    "WHERE status='running' AND (started_at IS NULL OR started_at < ?)",
                    (cutoff,),
                )
                self.db.execute("COMMIT")
                return int(cur.rowcount or 0)
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def next_index(self) -> int:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT val FROM meta WHERE key='counter'").fetchone()
                cur = int(row[0]) + 1 if row else 1
                self.db.execute("INSERT OR REPLACE INTO meta(key, val) VALUES('counter', ?)", (cur,))
                self.db.execute("COMMIT")
                return cur
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def add(
        self,
        url: str,
        depth: int,
        *,
        priority: float | None = None,
        query: str | None = None,
        anchor_text: str = "",
        filter_traps: bool = True,
    ) -> bool:
        if not url:
            return False
        if filter_traps and is_url_trap(url):
            return False
        host = (urllib.parse.urlsplit(url).netloc or "").lower()
        base_prio = float(priority) if priority is not None else score_url(url, anchor_text=anchor_text, query=query, depth=depth)
        with self._lock:
            bf = _bandit_mod()
            if bf is not None and priority is None:
                bf.init_pigeonhole_schema(self.db)
                bonus = bf.sample_template_bonus(self.db, url)
            else:
                bonus = 0.0
            prio = base_prio + bonus
            try:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute(
                    """INSERT OR IGNORE INTO urls(
                           url, depth, status, ts, attempts, host, priority, next_allowed_at
                       ) VALUES(?, ?, 'pending', ?, 0, ?, ?, 0.0)""",
                    (url, depth, time.time(), host, prio),
                )
                self.db.execute("COMMIT")
                return True
            except Exception:
                with contextlib.suppress(Exception):
                    self.db.execute("ROLLBACK")
                return False

    def done_urls(self) -> set[str]:
        with self._lock:
            return {
                r[0]
                for r in self.db.execute("SELECT url FROM urls WHERE status IN ('done','skip')")
            }

    def pending(self, limit: int) -> list[tuple[str, int]]:
        now = time.time()
        with self._lock:
            return list(
                self.db.execute(
                    """SELECT u.url, u.depth
                       FROM urls u
                       LEFT JOIN host_politeness hp ON hp.host = u.host
                       WHERE u.status='pending'
                         AND COALESCE(hp.next_allowed_at, 0.0) <= ?
                         AND COALESCE(u.next_allowed_at, 0.0) <= ?
                       ORDER BY u.priority DESC, u.depth ASC, u.ts ASC
                       LIMIT ?""",
                    (now, now, limit),
                )
            )

    def claim_pending(self, limit: int) -> list[tuple[str, int]]:
        """Atomically select and mark up to `limit` pending URLs as running respecting Best-First & host politeness."""
        now = time.time()
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                rows = list(
                    self.db.execute(
                        """SELECT u.url, u.depth
                           FROM urls u
                           LEFT JOIN host_politeness hp ON hp.host = u.host
                           WHERE u.status='pending'
                             AND COALESCE(hp.next_allowed_at, 0.0) <= ?
                             AND COALESCE(u.next_allowed_at, 0.0) <= ?
                           ORDER BY u.priority DESC, u.depth ASC, u.ts ASC
                           LIMIT ?""",
                        (now, now, limit),
                    )
                )
                for u, _ in rows:
                    self.db.execute(
                        "UPDATE urls SET status='running', started_at=?, attempts=COALESCE(attempts,0)+1 WHERE url=?",
                        (now, u),
                    )
                self.db.execute("COMMIT")
                return rows
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def record_host_throttle(
        self,
        url_or_host: str,
        *,
        retry_after_sec: float | None = None,
        status: int = 429,
        base_delay: float = 1.0,
        now: float | None = None,
    ) -> float:
        """Apply per-host exponential backoff with jitter & Retry-After honoring."""
        host = (urllib.parse.urlsplit(url_or_host).netloc if "://" in url_or_host else url_or_host).lower()
        if not host:
            return 0.0
        cur_now = float(time.time() if now is None else now)
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute(
                    "SELECT delay_sec, consecutive_429 FROM host_politeness WHERE host=?",
                    (host,),
                ).fetchone()
                consec = (int(row[1]) + 1) if row else 1
                exp_delay = float(base_delay) * (2.0 ** min(6, consec - 1)) + random.uniform(0.05, 0.35)
                delay = max(float(retry_after_sec), exp_delay) if retry_after_sec is not None else exp_delay
                if status not in (429, 503):
                    delay = float(base_delay)
                    consec = 0
                next_at = cur_now + delay
                self.db.execute(
                    """INSERT INTO host_politeness(host, next_allowed_at, delay_sec, consecutive_429)
                       VALUES(?, ?, ?, ?)
                       ON CONFLICT(host) DO UPDATE SET
                           next_allowed_at=excluded.next_allowed_at,
                           delay_sec=excluded.delay_sec,
                           consecutive_429=excluded.consecutive_429""",
                    (host, next_at, delay, consec),
                )
                self.db.execute("COMMIT")
                return round(delay, 3)
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def next_ready_wait(self) -> float | None:
        """Return seconds until next throttled pending URL becomes ready, 0.0 if ready now, or None if queue empty."""
        now = time.time()
        with self._lock:
            row = self.db.execute(
                """SELECT MIN(MAX(COALESCE(hp.next_allowed_at, 0.0), COALESCE(u.next_allowed_at, 0.0)))
                   FROM urls u
                   LEFT JOIN host_politeness hp ON hp.host = u.host
                   WHERE u.status='pending'"""
            ).fetchone()
        if not row or row[0] is None:
            return None
        return max(0.0, float(row[0]) - now)

    def requeue_if_retriable(self, url: str, *, max_attempts: int = 3, err: str = "") -> bool:
        """Return throttled URL back to 'pending' when attempts < max_attempts, else mark 'dead'."""
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT attempts FROM urls WHERE url=?", (url,)).fetchone()
                attempts = int(row[0]) if (row and row[0] is not None) else 0
                if attempts < max(1, int(max_attempts)):
                    self.db.execute(
                        "UPDATE urls SET status='pending', err=?, ts=? WHERE url=?",
                        (err[:500], time.time(), url),
                    )
                    requeued = True
                else:
                    self.db.execute(
                        "UPDATE urls SET status='dead', err=?, ts=? WHERE url=?",
                        (err[:500], time.time(), url),
                    )
                    requeued = False
                self.db.execute("COMMIT")
                return requeued
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def has_similar_content(self, text_or_simhash: str, *, max_hamming: int = 3) -> bool:
        """Return True if an already-done URL has SimHash distance <= `max_hamming` (O(1) 4-band Pigeonhole B-tree)."""
        target = (
            text_or_simhash
            if len(text_or_simhash) == 16 and all(c in "0123456789abcdefABCDEF" for c in text_or_simhash)
            else simhash64(text_or_simhash)
        )
        with self._lock:
            bf = _bandit_mod()
            if bf is not None and max_hamming <= 3:
                bf.init_pigeonhole_schema(self.db)
                if bf.query_pigeonhole_near_dup(self.db, target, max_hamming=max_hamming):
                    return True
            rows = self.db.execute(
                "SELECT simhash FROM urls WHERE status='done' AND simhash != '' ORDER BY ts DESC LIMIT 64"
            ).fetchall()
        return any(simhash_distance(target, str(r[0])) <= max_hamming for r in rows)

    def mark(self, url: str, status: str, engine="", title="", digest="", err="", simhash: str = "") -> None:
        with self._lock:
            bf = _bandit_mod()
            if bf is not None:
                bf.init_pigeonhole_schema(self.db)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "UPDATE urls SET status=?,engine=?,title=?,sha=?,err=?,ts=?,simhash=COALESCE(NULLIF(?, ''), simhash) WHERE url=?",
                    (status, engine, title[:300], digest, err[:500], time.time(), simhash, url),
                )
                if bf is not None and status == "done" and simhash:
                    bf.index_simhash_pigeonhole(self.db, url, simhash)
                if bf is not None and status in ("done", "skip", "dead"):
                    is_dup = err == "simhash_near_dup"
                    rew = 1.0 if status == "done" else (0.05 if is_dup else 0.0)
                    bf.update_template_bandit(self.db, url, reward=rew, is_near_dup=is_dup)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def reset_for_fresh(self) -> None:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("DELETE FROM urls")
                self.db.execute("DELETE FROM pages")
                self.db.execute("DELETE FROM host_politeness")
                with contextlib.suppress(sqlite3.OperationalError):
                    self.db.execute("DELETE FROM simhash_bands")
                    self.db.execute("DELETE FROM template_bandits")
                self.db.execute("DELETE FROM meta WHERE key='counter'")
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def save_page(self, url: str, md_path: str, digest: str, nbytes: int) -> None:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "INSERT OR REPLACE INTO pages(url,md_path,sha,bytes,ts) VALUES(?,?,?,?,?)",
                    (url, md_path, digest, nbytes, time.time()),
                )
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self.db.execute("SELECT status, COUNT(*) FROM urls GROUP BY status").fetchall())

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(Exception):
                self.db.close()


class Robots:
    _DENY_POLICY = object()

    def __init__(self, proxy: str | None = None, allow_private: bool = False):
        self.cache: dict[str, object | None] = {}
        self._lock = threading.RLock()
        self.proxy = proxy
        self.allow_private = allow_private

    def allowed(self, url: str) -> bool:
        try:
            from protego import Protego
        except Exception:
            return True
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.netloc or "").lower()
        scheme = parsed.scheme.lower() if parsed.scheme.lower() in ("http", "https") else "https"
        if not host:
            return False
        cache_key = f"{scheme}://{host}"
        with self._lock:
            cached = self.cache.get(cache_key, "__MISS__")
        if cached == "__MISS__":
            from .engines import http_engine

            robots_url = f"{scheme}://{host}/robots.txt"
            p = http_engine.run(
                robots_url,
                timeout=10,
                proxy=self.proxy,
                private=self.allow_private,
                max_retries=0,
                max_bytes=512 * 1024,
            )
            if p.error.startswith(("rejected:", "network_policy_rejected:", "network_error:", "body_limit:")):
                parsed_obj: object | None = self._DENY_POLICY
            elif p.status >= 400 or p.error:
                parsed_obj = None
            else:
                txt = (p.html or p.text or "")[:512 * 1024]
                try:
                    parsed_obj = Protego.parse(txt) if txt else None
                except Exception:
                    parsed_obj = None
            with self._lock:
                self.cache[cache_key] = parsed_obj
                cached = parsed_obj
        if cached is self._DENY_POLICY:
            return False
        if cached is None:
            return True
        try:
            return bool(cached.can_fetch(url, UA_DEFAULT))  # type: ignore[union-attr]
        except Exception:
            return True
