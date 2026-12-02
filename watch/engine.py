"""Zero-token Web Watch + Incremental Diff Alerts backed by SQLite WAL, ETag/304, and SimHash64."""

from __future__ import annotations

import contextlib
import difflib
import html as html_lib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from core.env import STATE_DIR
from crawl.cond_cache import simhash64, simhash_distance, xxh3_64_hex
from crawl.models import fast_html_to_markdown

DEFAULT_WATCH_DB = STATE_DIR / "watches.db"


def _isolate_content(html: str, selector: str = "", json_pointer: str = "") -> str:
    if json_pointer:
        with contextlib.suppress(ValueError, KeyError, IndexError, TypeError):
            obj = json.loads(html)
            for part in json_pointer.strip("/").split("/"):
                if not part:
                    continue
                if isinstance(obj, list):
                    obj = obj[int(part)]
                elif isinstance(obj, dict):
                    obj = obj[part]
            return json.dumps(obj, ensure_ascii=False, sort_keys=True)
    if selector:
        with contextlib.suppress(ImportError, ValueError, RuntimeError):
            from selectolax.lexbor import LexborHTMLParser as HTMLParser

            tree = HTMLParser(html or "")
            nodes = tree.css(selector)
            if nodes:
                return "\n".join(n.text(deep=True, separator=" ").strip() for n in nodes if n.text(deep=True).strip())
    return fast_html_to_markdown(html or "")


class WatchEngine:
    """Local SQLite WAL monitor executing ETag/304 + XXH3 + SimHash64 checks at 0 steady-state LLM tokens."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else Path(os.environ.get("WSC_WATCH_DB") or DEFAULT_WATCH_DB)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT DEFAULT '',
                url TEXT NOT NULL,
                selector TEXT DEFAULT '',
                json_pointer TEXT DEFAULT '',
                interval_sec INT DEFAULT 3600,
                hamming_threshold INT DEFAULT 1,
                llm_predicate TEXT DEFAULT '',
                webhook_url TEXT DEFAULT '',
                last_etag TEXT DEFAULT '',
                last_modified TEXT DEFAULT '',
                last_xxh3 TEXT DEFAULT '',
                last_simhash64 TEXT DEFAULT '',
                last_text TEXT DEFAULT '',
                last_checked_at REAL DEFAULT 0.0,
                last_changed_at REAL DEFAULT 0.0,
                created_at REAL NOT NULL
            )"""
        )
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS watch_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                watch_id INT NOT NULL,
                xxh3 TEXT NOT NULL,
                simhash64 TEXT NOT NULL,
                text_content TEXT NOT NULL,
                diff_text TEXT DEFAULT '',
                captured_at REAL NOT NULL
            )"""
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_watch_snap_wid ON watch_snapshots(watch_id, captured_at DESC)")

    def add_watch(
        self,
        *,
        url: str,
        name: str = "",
        selector: str = "",
        json_pointer: str = "",
        interval_sec: int = 3600,
        hamming_threshold: int = 1,
        llm_predicate: str = "",
        webhook_url: str = "",
    ) -> int:
        now = time.time()
        with self._lock:
            cur = self.db.execute(
                """INSERT INTO watches(
                    name, url, selector, json_pointer, interval_sec, hamming_threshold,
                    llm_predicate, webhook_url, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name or url, url, selector, json_pointer, int(interval_sec), int(hamming_threshold), llm_predicate, webhook_url, now),
            )
            return int(cur.lastrowid)

    def list_watches(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                """SELECT id, name, url, selector, interval_sec, last_etag, last_xxh3, last_checked_at, last_changed_at
                   FROM watches ORDER BY id ASC"""
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "name": str(r[1]),
                "url": str(r[2]),
                "selector": str(r[3]),
                "interval_sec": int(r[4]),
                "last_etag": str(r[5]),
                "last_xxh3": str(r[6]),
                "last_checked_at": float(r[7]),
                "last_changed_at": float(r[8]),
            }
            for r in rows
        ]

    def evaluate_fetch(
        self,
        watch_id: int,
        *,
        status: int,
        html: str,
        etag: str = "",
        last_modified: str = "",
    ) -> dict[str, Any]:
        """Evaluate an HTTP check cleanly (isolated from reverse-proxy 304 cache pollution)."""
        now = time.time()
        with self._lock:
            row = self.db.execute(
                """SELECT url, selector, json_pointer, hamming_threshold, last_xxh3, last_simhash64, last_text
                   FROM watches WHERE id = ?""",
                (int(watch_id),),
            ).fetchone()
            if not row:
                return {"ok": False, "changed": False, "error": f"watch_not_found: {watch_id}", "llm_tokens": 0}
            url, selector, json_ptr, h_thresh, prev_xxh3, prev_sh64, prev_text = row

            if int(status) == 304:
                self.db.execute("UPDATE watches SET last_checked_at = ? WHERE id = ?", (now, int(watch_id)))
                return {"ok": True, "watch_id": int(watch_id), "status": 304, "changed": False, "llm_tokens": 0, "diff": ""}

            isolated = _isolate_content(html, selector=selector, json_pointer=json_ptr)
            cur_xxh3 = xxh3_64_hex(isolated)
            cur_sh64 = simhash64(isolated)

            if prev_xxh3 and cur_xxh3 == prev_xxh3:
                self.db.execute(
                    "UPDATE watches SET last_checked_at = ?, last_etag = ?, last_modified = ? WHERE id = ?",
                    (now, etag or "", last_modified or "", int(watch_id)),
                )
                return {"ok": True, "watch_id": int(watch_id), "status": int(status), "changed": False, "llm_tokens": 0, "diff": ""}

            hdist = simhash_distance(prev_sh64, cur_sh64) if prev_sh64 else 64
            if prev_xxh3 and hdist < max(1, int(h_thresh)) and isolated.strip() == (prev_text or "").strip():
                self.db.execute("UPDATE watches SET last_checked_at = ? WHERE id = ?", (now, int(watch_id)))
                return {"ok": True, "watch_id": int(watch_id), "status": int(status), "changed": False, "llm_tokens": 0, "diff": ""}

            diff_lines = list(
                difflib.unified_diff(
                    (prev_text or "").splitlines(),
                    isolated.splitlines(),
                    fromfile="previous",
                    tofile="current",
                    lineterm="",
                )
            )
            diff_txt = "\n".join(diff_lines)
            self.db.execute(
                """UPDATE watches SET
                       last_etag = ?, last_modified = ?, last_xxh3 = ?, last_simhash64 = ?,
                       last_text = ?, last_checked_at = ?, last_changed_at = ?
                   WHERE id = ?""",
                (etag or "", last_modified or "", cur_xxh3, cur_sh64, isolated, now, now, int(watch_id)),
            )
            self.db.execute(
                """INSERT INTO watch_snapshots(watch_id, xxh3, simhash64, text_content, diff_text, captured_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (int(watch_id), cur_xxh3, cur_sh64, isolated, diff_txt, now),
            )
            return {
                "ok": True,
                "watch_id": int(watch_id),
                "url": url,
                "status": int(status),
                "changed": True,
                "hamming_distance": hdist,
                "xxh3": cur_xxh3,
                "diff": diff_txt,
                "llm_tokens": 0,
            }

    def render_rss(self, *, limit: int = 20) -> str:
        with self._lock:
            rows = self.db.execute(
                """SELECT w.name, w.url, s.diff_text, s.text_content, s.captured_at
                   FROM watch_snapshots s
                   JOIN watches w ON w.id = s.watch_id
                   ORDER BY s.captured_at DESC, s.id DESC
                   LIMIT ?""",
                (int(limit),),
            ).fetchall()
        items_xml = []
        for name, url, diff_txt, txt, ts in rows:
            pub = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(float(ts)))
            desc = html_lib.escape((diff_txt or txt)[:1500])
            items_xml.append(
                f"  <item>\n"
                f"    <title>{html_lib.escape(str(name))}</title>\n"
                f"    <link>{html_lib.escape(str(url))}</link>\n"
                f"    <pubDate>{pub}</pubDate>\n"
                f"    <description>{desc}</description>\n"
                f"  </item>"
            )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0"><channel>\n'
            '  <title>WebSearchCrawl Semantic Watch Feed</title>\n'
            '  <link>http://127.0.0.1/ui</link>\n'
            '  <description>Zero-token incremental change feed</description>\n'
            + "\n".join(items_xml)
            + "\n</channel></rss>\n"
        )

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(sqlite3.Error, OSError):
                self.db.close()
