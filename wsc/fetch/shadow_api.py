"""L2 Unbrowse-style Shadow API loop: HAR 1.2 + Scrapling `StealthySession(record_requests=True, page_setup=...)` discovery -> persistent SQLite route catalog -> `$0` SSRF-safe pure HTTP replay."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.fetch.http import fetch_http
from wsc.kernel.config import STATE_DIR, find_chrome, sqlite_journal_mode
from wsc.kernel.net_guard import NetGuardError, is_safe_subresource_url, scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled

_SEG_ID_RE = re.compile(r"^(?:\d+|[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,})$", re.I)
_DB_LOCK = threading.Lock()


def _routes_db(db_path: str | Path | None = None) -> Path:
    return Path(db_path) if db_path else (STATE_DIR / "shadow_routes.db")


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.execute(f"PRAGMA journal_mode={sqlite_journal_mode(path)}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shadow_routes (
            host TEXT NOT NULL,
            method TEXT NOT NULL,
            path_template TEXT NOT NULL,
            sample_url TEXT NOT NULL,
            status INTEGER DEFAULT 200,
            content_type TEXT DEFAULT 'application/json',
            updated_at REAL NOT NULL,
            PRIMARY KEY (host, method, path_template)
        )
        """
    )
    conn.commit()
    return conn


def parameterize_path(path: str) -> str:
    """Parameterize numeric/UUID/hex path segments into `{id}` (single) or `{id1}`, `{id2}`, ... (multiple)."""
    segs = (path or "/").split("/")
    id_positions = [i for i, s in enumerate(segs) if _SEG_ID_RE.match(s)]
    if len(id_positions) <= 1:
        return "/".join(("{id}" if _SEG_ID_RE.match(s) else s) for s in segs)
    out = list(segs)
    for n, pos in enumerate(id_positions, 1):
        out[pos] = f"{{id{n}}}"
    return "/".join(out)


def save_shadow_routes(routes: list[dict[str, Any]], *, db_path: str | Path | None = None) -> int:
    if not routes:
        return 0
    now = time.time()
    p = _routes_db(db_path)
    with _DB_LOCK:
        with contextlib.closing(_connect(p)) as conn:
            for r in routes:
                host = str(r.get("host") or "").lower()
                method = str(r.get("method") or "GET").upper()
                tpl = str(r.get("path_template") or "")
                sample = scrub_credentials(str(r.get("sample_url") or r.get("url") or ""))
                if not host or not tpl or not sample:
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO shadow_routes(host, method, path_template, sample_url, status, content_type, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (host, method, tpl, sample, int(r.get("status") or 200), str(r.get("content_type") or "application/json"), now),
                )
            conn.commit()
    return len(routes)


def lookup_shadow_routes(host_or_url: str, *, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    raw = (host_or_url or "").strip()
    host = (urllib.parse.urlsplit(raw).netloc or raw).lower()
    p = _routes_db(db_path)
    if not p.is_file():
        return []
    with _DB_LOCK:
        with contextlib.closing(_connect(p)) as conn:
            rows = conn.execute(
                "SELECT host, method, path_template, sample_url, status, content_type, updated_at FROM shadow_routes WHERE host = ? ORDER BY updated_at DESC LIMIT 30",
                (host,),
            ).fetchall()
    return [
        {
            "host": r[0],
            "method": r[1],
            "path_template": r[2],
            "sample_url": r[3],
            "status": r[4],
            "content_type": r[5],
            "updated_at": r[6],
        }
        for r in rows
    ]


def compile_har_routes(har_path: str | Path, *, save: bool = False, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Compile browser HAR 1.2 JSON captures into parameterized same-site JSON GET route templates."""
    raw = json.loads(Path(har_path).read_text(encoding="utf-8"))
    entries = (raw.get("log") or {}).get("entries") or []
    seen: set[tuple[str, str]] = set()
    routes: list[dict[str, Any]] = []
    for e in entries:
        req = e.get("request") or {}
        resp = e.get("response") or {}
        method = str(req.get("method") or "GET").upper()
        url = str(req.get("url") or "").strip()
        mime = str(((resp.get("content") or {}).get("mimeType") or "")).lower()
        if method != "GET" or "json" not in mime:
            continue
        try:
            clean, _ = validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError:
            continue
        sp = urllib.parse.urlsplit(clean)
        tpl = parameterize_path(sp.path)
        key = (sp.netloc.lower(), tpl)
        if key not in seen:
            seen.add(key)
            routes.append({
                "host": sp.netloc.lower(),
                "method": "GET",
                "path_template": tpl,
                "sample_url": scrub_credentials(clean),
                "status": int(resp.get("status") or 200),
                "content_type": mime,
            })
    if save and routes:
        save_shadow_routes(routes, db_path=db_path)
    return routes


def discover_shadow_apis(url: str, *, timeout: float = 30.0, private: bool = False, save: bool = True, db_path: str | Path | None = None) -> dict[str, Any]:
    """Unbrowse-style Shadow API discovery using Scrapling `StealthySession(record_requests=True)` with pre-nav `page_setup` SSRF guard."""
    if not is_module_enabled("browser_scrapling"):
        return {"ok": False, "error": "detached: browser_scrapling disabled", "apis": []}
    try:
        clean_url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.state}: {exc.reason}"), "apis": []}

    try:
        from scrapling.fetchers import StealthySession

        apis: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        with StealthySession(
            headless=True,
            real_chrome=bool(find_chrome()),
            network_idle=True,
            block_ads=True,
            record_requests=True,
            max_recorded_requests=150,
            timeout=int(timeout * 1000),
        ) as sess:
            def _guard_setup_sync(page: Any) -> Any:
                if not private:
                    if not hasattr(page, "route"):
                        raise NetGuardError("scrapling shadow page.route unavailable (fail-closed)", state="network_policy_rejected")
                    page.route("**/*", lambda rt: rt.continue_() if is_safe_subresource_url(rt.request.url) else rt.abort("blockedbyclient"))
                    if hasattr(page, "route_web_socket"):
                        page.route_web_socket("**/*", lambda ws: ws.connect_to_server() if is_safe_subresource_url(ws.url) else ws.close(code=1008, reason="blockedbyclient"))
                return page

            sess.fetch(clean_url, page_setup=_guard_setup_sync)
            recs = sess.network.search(limit=150) if hasattr(sess, "network") else []
            for r in recs or []:
                is_dict = isinstance(r, dict)
                req_url = str((r.get("url") if is_dict else getattr(r, "url", "")) or "")
                raw_method = (r.get("method") if is_dict else getattr(r, "method", None)) or "GET"
                method = str(raw_method).upper()
                raw_status = (r.get("status") if is_dict else getattr(r, "status", None))
                try:
                    status = int(raw_status) if raw_status is not None else 200
                except (TypeError, ValueError):
                    status = 200
                hdrs = (
                    (r.get("response_headers") or r.get("headers") or {})
                    if is_dict
                    else (getattr(r, "response_headers", None) or getattr(r, "headers", None) or {})
                )
                ctype = str({str(k).lower(): str(v) for k, v in dict(hdrs).items()}.get("content-type", "")).lower()
                if "json" not in ctype and "/api/" not in req_url.lower() and "graphql" not in req_url.lower():
                    continue
                try:
                    safe_u, _ = validate_public_url(req_url, allow_private=private, resolve_dns=False)
                except NetGuardError:
                    continue
                sp = urllib.parse.urlsplit(safe_u)
                tpl = parameterize_path(sp.path)
                key = (method, f"{sp.netloc.lower()}{tpl}")
                if key not in seen:
                    seen.add(key)
                    apis.append({
                        "host": sp.netloc.lower(),
                        "method": method,
                        "path_template": tpl,
                        "url": scrub_credentials(safe_u),
                        "sample_url": scrub_credentials(safe_u),
                        "status": status,
                        "content_type": ctype or "application/json",
                    })
        saved = save_shadow_routes(apis, db_path=db_path) if (save and apis) else 0
        return {"ok": True, "engine": "scrapling:network_recorder", "page_url": clean_url, "count": len(apis), "saved_routes": saved, "apis": apis}
    except Exception as exc:
        return {"ok": False, "engine": "scrapling:network_recorder", "page_url": clean_url, "error": scrub_credentials(str(exc)), "apis": []}


def replay_shadow_api(
    host_or_url: str,
    *,
    params: dict[str, str] | None = None,
    timeout: float = 15.0,
    proxy: str | None = None,
    private: bool = False,
    use_cache: bool = True,
    record_warc: Path | None = None,
    exact_path: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Replay a previously discovered GET JSON Shadow API over `$0` pure HTTP (honoring proxy/private/cache/WARC and optional exact path matching)."""
    routes = lookup_shadow_routes(host_or_url, db_path=db_path)
    get_routes = [r for r in routes if r["method"] == "GET"]
    if not get_routes:
        return {"ok": False, "error": f"no cached GET shadow route for {host_or_url}"}

    sp_req = urllib.parse.urlsplit((host_or_url or "").strip())
    req_path = sp_req.path or ""
    has_scheme_url = bool(sp_req.scheme and sp_req.netloc)
    get_route: dict[str, Any] | None = None
    matched_template = False
    if req_path and req_path != "/":
        req_tpl = parameterize_path(req_path)
        get_route = next((r for r in get_routes if r.get("path_template") == req_tpl), None)
        matched_template = get_route is not None
        if get_route is None and exact_path:
            return {"ok": False, "error": f"no shadow route matching path template '{req_tpl}'"}
    if get_route is None:
        if exact_path:
            return {"ok": False, "error": f"no exact shadow route match for {host_or_url}"}
        get_route = get_routes[0]

    target = get_route["sample_url"]
    if has_scheme_url and matched_template:
        sp_t = urllib.parse.urlsplit(target)
        target = urllib.parse.urlunsplit((sp_t.scheme, sp_t.netloc, req_path, sp_req.query, ""))
    if params:
        sp = urllib.parse.urlsplit(target)
        path = get_route["path_template"]
        for k, v in params.items():
            path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=""))
        target = urllib.parse.urlunsplit((sp.scheme, sp.netloc, path, sp.query, ""))
    pg = fetch_http(
        target,
        timeout=timeout,
        headers={"Accept": "application/json"},
        proxy=proxy,
        private=private,
        use_cache=use_cache and not private,
        record_warc=record_warc,
        follow_alt_md=False,
        probe_rsc=False,
    )
    parsed: Any = None
    json_ok = False
    err = pg.error
    if pg.ok():
        try:
            parsed = json.loads(pg.markdown)
            json_ok = True
        except ValueError as exc:
            json_ok = False
            err = f"shadow_api_invalid_json: {exc}"
    return {
        "ok": bool(pg.ok() and json_ok),
        "engine": "shadow_api:http_replay",
        "url": pg.url,
        "status": pg.status,
        "elapsed_ms": round(pg.elapsed_ms, 1),
        "json_parsed": json_ok,
        "data": parsed,
        "raw_preview": pg.markdown[:1000] if not json_ok else "",
        "error": err,
    }
