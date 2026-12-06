"""Upgrade #4 — `Unbrowse` Shadow API Discovery & `<100ms` Pure-HTTP Replay (`arXiv:2604.00694`)."""

from __future__ import annotations

import contextlib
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
from core.sqlite_util import connect_wal
from wsc.contracts import CapsuleManifest, ContractCase, FetchOutcome, FetchRequest, parse_content_signals_headers
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="shadow_api_replay",
    slot="shadow_api",
    version="3.0.0",
    spdx_license="MIT",
    description="Learns parameterized XHR/GraphQL/RSC endpoints once from browser traffic and replays over pooled HTTP.",
    contracts=(ContractCase(name="shadow_route_parameterize", url="https://app.example.com/items/42", expect_status=200, min_chars=20),),
)
DEFAULT_SHADOW_DB = STATE_DIR / "shadow_routes.db"
_SENSITIVE_HDR_RE = re.compile(r"(?:auth|cookie|token|secret|key|session|csrf|xsrf|sig)", re.I)
_SENSITIVE_QUERY_RE = re.compile(r"(?:token|secret|key|auth|sig|password|session)", re.I)
_NOISE_API_RE = re.compile(r"(?:google-analytics|googletagmanager|sentry\.io|segment\.io|mixpanel|hotjar|clarity\.ms|doubleclick|/telemetry|/metrics|/ping)", re.I)
_DB_LOCK = threading.RLock()


def _same_registrable_site(host_a: str, host_b: str) -> bool:
    a, b = host_a.strip(".").lower(), host_b.strip(".").lower()
    if not a or not b:
        return False
    if a == b or a.endswith("." + b) or b.endswith("." + a):
        return True
    pa, pb = a.split("."), b.split(".")
    return len(pa) >= 2 and len(pb) >= 2 and pa[-2:] == pb[-2:]


_SHADOW_INIT_SQL = (
    """CREATE TABLE IF NOT EXISTS shadow_routes (
        domain TEXT NOT NULL, page_skeleton TEXT NOT NULL, method TEXT NOT NULL,
        api_template TEXT NOT NULL, accept_hdr TEXT DEFAULT 'application/json',
        extra_headers_json TEXT DEFAULT '{}', hits INT DEFAULT 0, failures INT DEFAULT 0,
        active INT DEFAULT 1, updated_at REAL NOT NULL, PRIMARY KEY (domain, page_skeleton)
    )""",
)


def _open_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(db_path) if db_path else Path(os.environ.get("WSC_SHADOW_DB") or DEFAULT_SHADOW_DB)
    return connect_wal(p, owner="shadow_api", init_sql=_SHADOW_INIT_SQL)


def _path_skeleton_and_vars(url: str) -> tuple[str, str, dict[str, str]]:
    p = urllib.parse.urlsplit(url)
    dom = (p.hostname or "").lower()
    segs = [s for s in (p.path or "/").split("/") if s]
    skel_parts: list[str] = []
    bindings: dict[str, str] = {}
    dyn_idx = 0
    for idx, seg in enumerate(segs):
        if idx > 0 and (any(ch.isdigit() for ch in seg) or len(seg) >= 16 or ("-" in seg and idx == len(segs) - 1)):
            dyn_idx += 1
            k = f"p{dyn_idx}"
            skel_parts.append(f"{{{k}}}")
            bindings[k] = seg
        else:
            skel_parts.append(seg.lower())
    for qk, qv in urllib.parse.parse_qsl(p.query, keep_blank_values=False):
        if not _SENSITIVE_QUERY_RE.search(qk) and 1 <= len(qv) <= 120:
            bindings[f"q_{qk}"] = qv
    return dom, "/" + "/".join(skel_parts), bindings


def parameterize_api_url(page_url: str, api_url: str) -> tuple[str, str, str] | None:
    if not page_url or not api_url or _NOISE_API_RE.search(api_url):
        return None
    dom, skel, bindings = _path_skeleton_and_vars(page_url)
    ap = urllib.parse.urlsplit(api_url)
    api_host = (ap.hostname or "").lower()
    if not dom or not _same_registrable_site(dom, api_host) or ap.scheme.lower() not in ("http", "https") or ap.username or ap.password:
        return None
    if any(_SENSITIVE_QUERY_RE.search(qk) for qk, _ in urllib.parse.parse_qsl(ap.query, keep_blank_values=True)):
        return None
    matched = False
    path_vars = {v: k for k, v in bindings.items() if not k.startswith("q_")}
    api_segs: list[str] = []
    for seg in (ap.path or "/").split("/"):
        if not seg:
            continue
        unq = urllib.parse.unquote(seg)
        if seg in path_vars:
            api_segs.append(f"{{{path_vars[seg]}}}")
            matched = True
        elif unq in path_vars:
            api_segs.append(f"{{{path_vars[unq]}}}")
            matched = True
        elif len(seg) >= 28 and re.fullmatch(r"[A-Za-z0-9._-]+", seg):
            return None
        else:
            api_segs.append(seg)
    q_parts: list[str] = []
    for qk, qv in urllib.parse.parse_qsl(ap.query, keep_blank_values=True):
        qvar = f"q_{qk}"
        if qvar in bindings and bindings[qvar] == qv:
            q_parts.append(f"{urllib.parse.quote(qk, safe='')}={{{qvar}}}")
            matched = True
        else:
            match_k = next((vn for vn, vv in bindings.items() if len(vv) >= 3 and vv == qv), None)
            if match_k:
                q_parts.append(f"{urllib.parse.quote(qk, safe='')}={{{match_k}}}")
                matched = True
            else:
                q_parts.append(f"{urllib.parse.quote(qk, safe='')}={urllib.parse.quote(qv, safe='')}")
    rebuilt_path = "/" + "/".join(api_segs)
    rebuilt_query = "&".join(q_parts)
    tpl = urllib.parse.urlunsplit((ap.scheme, ap.netloc, rebuilt_path, rebuilt_query, ""))
    return (dom, skel, tpl) if (matched or not bindings) else None


def learn_shadow_routes(page_url: str, exchanges: list[dict[str, Any]], *, db_path: str | Path | None = None) -> int:
    if os.environ.get("PYTEST_CURRENT_TEST") and db_path is None and not os.environ.get("WSC_SHADOW_DB"):
        return 0
    best: tuple[int, str, str, str, str, str, dict[str, str]] | None = None
    for ex in exchanges or []:
        method = str(ex.get("method") or "GET").upper()
        body = str(ex.get("body") or "")
        ctype = str(ex.get("content_type") or "application/json")
        if method != "GET" or len(body) < 120:
            continue
        param = parameterize_api_url(page_url, str(ex.get("url") or ""))
        if param is None:
            continue
        dom, skel, tpl = param
        safe_hdrs = {str(k): str(v) for k, v in (ex.get("request_headers") or {}).items() if not _SENSITIVE_HDR_RE.search(str(k)) and str(k).lower().startswith(("x-", "rsc", "next-"))}
        acc = "text/x-component" if "x-component" in ctype.lower() else "application/json"
        if best is None or len(body) > best[0]:
            best = (len(body), dom, skel, method, tpl, acc, safe_hdrs)
    if best is None:
        return 0
    _, dom, skel, method, tpl, acc, safe_hdrs = best
    with _DB_LOCK:
        conn = _open_db(db_path)
        conn.execute(
            """INSERT INTO shadow_routes(domain, page_skeleton, method, api_template, accept_hdr, extra_headers_json, hits, failures, active, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 0, 0, 1, ?)
               ON CONFLICT(domain, page_skeleton) DO UPDATE SET
                   api_template=excluded.api_template, accept_hdr=excluded.accept_hdr,
                   extra_headers_json=excluded.extra_headers_json, failures=0, active=1, updated_at=excluded.updated_at""",
            (dom, skel, method, tpl, acc, json.dumps(safe_hdrs, ensure_ascii=False), time.time()),
        )
    return 1


def replay_shadow_route(url: str, *, timeout: float = 12.0, proxy: str | None = None, private: bool = False, db_path: str | Path | None = None, transport_fn: Any = None) -> FetchOutcome | None:
    if os.environ.get("PYTEST_CURRENT_TEST") and db_path is None and not os.environ.get("WSC_SHADOW_DB"):
        return None
    p_file = Path(db_path) if db_path else Path(os.environ.get("WSC_SHADOW_DB") or DEFAULT_SHADOW_DB)
    if not p_file.is_file():
        return None
    dom, skel, bindings = _path_skeleton_and_vars(url)
    if not dom:
        return None
    with _DB_LOCK:
        conn = _open_db(p_file)
        row = conn.execute("SELECT api_template, accept_hdr, extra_headers_json, failures FROM shadow_routes WHERE domain = ? AND page_skeleton = ? AND active = 1", (dom, skel)).fetchone()
    if not row:
        return None
    tpl, accept_hdr, extra_json, failures = str(row[0]), str(row[1]), str(row[2] or "{}"), int(row[3] or 0)
    target_api = tpl
    for k, v in bindings.items():
        target_api = target_api.replace(f"{{{k}}}", urllib.parse.quote(v, safe=""))
    if "{" in target_api and "}" in target_api:
        return None

    t0 = time.time()
    try:
        extra_hdrs = json.loads(extra_json)
    except ValueError:
        extra_hdrs = {}
    req_hdrs = {"Accept": accept_hdr, **(extra_hdrs if isinstance(extra_hdrs, dict) else {})}
    try:
        if transport_fn is not None:
            status, raw_bytes, resp_hdrs, final_u, _ = transport_fn(target_api, headers=req_hdrs, timeout=timeout, proxy=proxy, private=private)
        else:
            from core.net_guard import validate_public_url
            from curl_cffi import requests as cr

            validate_public_url(target_api, allow_private=private)
            r = cr.get(target_api, impersonate="chrome", headers=req_hdrs, timeout=timeout, allow_redirects=False)
            status, raw_bytes = int(r.status_code), bytes(r.content or b"")
            resp_hdrs, final_u = {str(k).lower(): str(v) for k, v in (r.headers or {}).items()}, target_api

        if 200 <= status < 300 and len(raw_bytes) >= 40:
            from crawl.hydration import extract_xhr_json_markdown

            txt_raw = raw_bytes.decode("utf-8", errors="replace")
            md, plain = extract_xhr_json_markdown([txt_raw])
            if not md and txt_raw.lstrip().startswith(("{", "[")):
                md, plain = f"```json\n{txt_raw[:120000]}\n```", txt_raw
            if md:
                signals = parse_content_signals_headers(resp_hdrs)
                if failures > 0:
                    with _DB_LOCK, contextlib.suppress(Exception):
                        c2 = _open_db(p_file)
                        c2.execute("UPDATE shadow_routes SET failures = 0, updated_at = ? WHERE domain = ? AND page_skeleton = ?", (time.time(), dom, skel))
                return FetchOutcome(url=url, final_url=final_u, status=status, engine="http:shadow_api_replay", markdown=md, text=plain, raw_bytes=raw_bytes, headers=resp_hdrs, meta={"shadow_api_url": target_api, "hydration_source": "shadow_api_replay"}, signals=signals, elapsed_ms=round((time.time() - t0) * 1000.0, 2))
        with _DB_LOCK, contextlib.suppress(Exception):
            c2 = _open_db(p_file)
            c2.execute("UPDATE shadow_routes SET failures = ?, active = ?, updated_at = ? WHERE domain = ? AND page_skeleton = ?", (failures + 1, 0 if (failures + 1) >= 2 else 1, time.time(), dom, skel))
    except Exception:
        return None
    return None


class ShadowApiReplayCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST

    @hookimpl
    def wsc_replay_shadow_api(self, request: FetchRequest) -> FetchOutcome | None:
        return replay_shadow_route(request.url, timeout=min(12.0, request.timeout), proxy=request.proxy, private=request.private)

    @hookimpl
    def wsc_learn_shadow_api(self, page_url: str, exchanges: list[dict[str, Any]]) -> int:
        return learn_shadow_routes(page_url, exchanges)


def create_capsule() -> ShadowApiReplayCapsule:
    return ShadowApiReplayCapsule()
