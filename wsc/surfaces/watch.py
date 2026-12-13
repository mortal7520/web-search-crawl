"""Shared watch operations for the CLI and MCP, with transport-specific formatting left to callers."""

from __future__ import annotations

from typing import Any


def _watch_check_one(url: str) -> dict[str, Any]:
    import contextlib
    import sqlite3
    from wsc.fetch.router import fetch
    from wsc.kernel.archive import read_markdown_blob
    from wsc.kernel.cache import _db_path, watch_touch_304, watch_update

    hdrs: dict[str, str] = {}
    db = _db_path()
    if db.is_file():
        try:
            with contextlib.closing(sqlite3.connect(str(db), timeout=5.0)) as conn:
                row = conn.execute("SELECT etag, last_modified FROM watches WHERE url = ?", (url,)).fetchone()
                if row:
                    if row[0]:
                        hdrs["If-None-Match"] = str(row[0])
                    if row[1]:
                        hdrs["If-Modified-Since"] = str(row[1])
        except Exception:
            pass

    pg = fetch(url, engine="auto", headers=hdrs or None, use_cache=False)
    if pg.status == 304:
        with contextlib.suppress(Exception):
            watch_touch_304(url, etag=str(pg.meta.get("etag") or ""), last_modified=str(pg.meta.get("last_modified") or ""))
        return {"ok": True, "url": url, "change_status": "same", "changed": False, "not_modified_304": True}
    if not pg.ok():
        return {"url": url, "ok": False, "error": pg.error}
    upd = watch_update(
        url,
        markdown=pg.markdown,
        etag=str(pg.meta.get("etag") or ""),
        last_modified=str(pg.meta.get("last_modified") or ""),
        archive_ref=pg.body_sha or str(pg.meta.get("archive_ref") or ""),
        resolve_archive=read_markdown_blob,
    )
    return {"ok": True, **upd}


def run_watch(action: str, url: str = "", label: str = "") -> dict[str, Any]:
    from wsc.kernel.cache import watch_add, watch_list
    from wsc.kernel.net_guard import NetGuardError, validate_public_url

    act = (action or "list").strip().lower()
    if act == "list":
        return {"ok": True, "watches": watch_list()}
    if act == "add":
        if not url:
            return {"ok": False, "error": "url required"}
        try:
            clean_u, _ = validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError as exc:
            return {"ok": False, "error": exc.reason}
        return watch_add(clean_u, label=label)
    if act == "check":
        targets = [url] if url else [w["url"] for w in watch_list()]
        out = [_watch_check_one(u) for u in targets]
        succeeded = sum(1 for r in out if r.get("ok"))
        failed = len(out) - succeeded
        return {"ok": failed == 0, "checked": len(out), "succeeded": succeeded, "failed": failed, "results": out}
    return {"ok": False, "error": f"unknown action: {act}"}
