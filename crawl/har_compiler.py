"""HAR-to-deterministic-API replay compiler (Playwright/Chrome/Ego-Lite HAR -> shadow_routes).

Parses standard HTTP Archive (HAR 1.2) captures, filters out static assets, telemetry,
non-JSON responses, and credential-bearing URLs, then compiles parameterized public API
routes into `shadow_api_replay` so subsequent fetches bypass Chromium in <50ms at $0 RAM.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.net_guard import NetGuardError, validate_public_url


def _header_map(raw_headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw_headers, list):
        return out
    for item in raw_headers:
        if isinstance(item, dict) and item.get("name"):
            out[str(item["name"]).strip().lower()] = str(item.get("value") or "").strip()
    return out


def extract_exchanges_from_har(
    har_data: dict[str, Any],
    *,
    allow_private: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Return `(primary_page_url, sanitized_json_exchanges)` from a parsed HAR 1.2 dict."""
    log = har_data.get("log") if isinstance(har_data, dict) else None
    if not isinstance(log, dict):
        return "", []

    page_url = ""
    pages = log.get("pages")
    if isinstance(pages, list) and pages:
        first_p = pages[0]
        if isinstance(first_p, dict):
            page_url = str(first_p.get("title") or "").strip()
            if not page_url.startswith(("http://", "https://")):
                page_url = ""

    entries = log.get("entries")
    if not isinstance(entries, list):
        return page_url, []

    exchanges: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        req = entry.get("request") or {}
        resp = entry.get("response") or {}
        if not isinstance(req, dict) or not isinstance(resp, dict):
            continue
        req_url = str(req.get("url") or "").strip()
        if not req_url.startswith(("http://", "https://")):
            continue
        method = str(req.get("method") or "GET").upper()
        status = int(resp.get("status") or 0)
        resp_hdrs = _header_map(resp.get("headers"))
        req_hdrs = _header_map(req.get("headers"))
        content = resp.get("content") if isinstance(resp.get("content"), dict) else {}
        ctype = str(content.get("mimeType") or resp_hdrs.get("content-type") or "").lower()

        if not page_url and method == "GET" and 200 <= status < 300 and "text/html" in ctype:
            page_url = req_url

        if method != "GET" or not (200 <= status < 300):
            continue
        if not any(tok in ctype for tok in ("application/json", "+json", "text/x-component")):
            continue
        try:
            validate_public_url(req_url, allow_private=allow_private, resolve_dns=False)
        except NetGuardError:
            continue

        body_text = str(content.get("text") or "")
        if len(body_text) < 120:
            continue
        exchanges.append(
            {
                "url": req_url,
                "method": method,
                "status": status,
                "content_type": ctype,
                "body": body_text,
                "request_headers": {
                    k: v
                    for k, v in req_hdrs.items()
                    if k in {"accept", "accept-language", "rsc", "next-router-state-tree"}
                },
            }
        )
    return page_url, exchanges


def compile_har_to_shadow_routes(
    har_src: str | Path | dict[str, Any],
    *,
    page_url: str | None = None,
    db_path: str | Path | None = None,
    allow_private: bool = False,
) -> dict[str, Any]:
    """Compile a HAR 1.2 file or dict into deterministic `shadow_api_replay` routes."""
    if isinstance(har_src, dict):
        har_data = har_src
    else:
        har_data = json.loads(Path(har_src).read_text(encoding="utf-8", errors="replace"))

    inferred_page, exchanges = extract_exchanges_from_har(har_data, allow_private=allow_private)
    target_page = (page_url or inferred_page).strip()
    if not target_page or not exchanges:
        return {"ok": False, "learned": 0, "page_url": target_page, "candidates": len(exchanges)}

    from wsc.capsules.shadow_api_replay import learn_shadow_routes

    learned = learn_shadow_routes(target_page, exchanges, db_path=db_path)
    return {
        "ok": learned > 0,
        "learned": int(learned),
        "page_url": target_page,
        "candidates": len(exchanges),
    }
