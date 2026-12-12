"""L5 Live 3-Bucket Canary Drift Triage (`NETWORK_OR_WAF_DRIFT` | `SELECTOR_DOM_DRIFT` | `SCHEMA_CONTRACT_DRIFT`)."""

from __future__ import annotations

import time
from typing import Any, Callable

from wsc.fetch.distill import extract_css, is_waf_challenge_shell
from wsc.fetch.router import fetch
from wsc.governance.audit import run_provenance_audit
from wsc.kernel.registry import check_tombstones, last_spec_error, load_modules

BUCKET_NETWORK = "NETWORK_OR_WAF_DRIFT"
BUCKET_SELECTOR = "SELECTOR_DOM_DRIFT"
BUCKET_SCHEMA = "SCHEMA_CONTRACT_DRIFT"


def classify_probe_failure(
    *,
    status: int = 0,
    html: str = "",
    markdown: str = "",
    error: str = "",
    selector_empty: bool = False,
    schema_invalid: bool = False,
) -> str:
    """Classify a probe failure deterministically into one of 3 actionable triage buckets."""
    if schema_invalid:
        return BUCKET_SCHEMA
    if status == 0 or status >= 400 or error or is_waf_challenge_shell(status, html, markdown):
        return BUCKET_NETWORK
    if selector_empty or len((markdown or "").strip()) < 40:
        return BUCKET_SELECTOR
    return BUCKET_SCHEMA


def run_canary(
    *,
    fetch_fn: Callable[..., Any] | None = None,
    target_url: str = "https://example.org",
    expected_selector: str = "p",
    expected_substring: str = "documentation examples",
) -> dict[str, Any]:
    """Run live end-to-end canary probes across schema/provenance, HTTP+distill, and CSS extraction with 3-bucket triage."""
    t0 = time.perf_counter()
    checks: list[dict[str, Any]] = []
    buckets: dict[str, list[str]] = {BUCKET_NETWORK: [], BUCKET_SELECTOR: [], BUCKET_SCHEMA: []}

    # 1. Schema & provenance contract check
    mods = load_modules()
    spec_err = last_spec_error()
    if not spec_err and (not mods or "kernel_core" not in mods):
        spec_err = "ValueError: missing or empty modules.toml registry"
    tombstones = check_tombstones()
    missing = [k for k, v in mods.items() if v.get("state") == "MISSING_CONTRACT"]
    prov = run_provenance_audit()
    schema_ok = bool(mods) and ("kernel_core" in mods) and (not spec_err) and (not tombstones) and (not missing) and bool(prov.get("ok"))
    checks.append({
        "name": "schema_and_provenance",
        "ok": schema_ok,
        "bucket": "" if schema_ok else BUCKET_SCHEMA,
        "details": {"spec_error": spec_err, "tombstones": tombstones, "missing_contracts": missing, "provenance_ok": prov.get("ok")},
    })
    if not schema_ok:
        buckets[BUCKET_SCHEMA].append("schema_and_provenance")

    # 2. Live HTTP + Distillation + Selector probe (archive=False so canary never spams archive blobs)
    do_fetch = fetch_fn or (lambda u: fetch(u, engine="http", timeout=15.0, use_cache=False, archive=False))
    html = ""
    md = ""
    status = 0
    err = ""
    eng = ""
    is_edge_md = False
    http_ok = False
    try:
        page = do_fetch(target_url)
        html = str(getattr(page, "html", "") or "")
        md = str(getattr(page, "markdown", "") or "")
        status = int(getattr(page, "status", 0) or 0)
        err = str(getattr(page, "error", "") or "")
        eng = str(getattr(page, "engine", "") or "")
        meta = getattr(page, "meta", None) or {}
        is_edge_md = bool(meta.get("edge_markdown"))
        http_ok = bool(getattr(page, "ok", lambda: 200 <= status < 400 and not err)()) and not is_waf_challenge_shell(status, html, md)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"

    extracted: list[str] = []
    extract_err = ""
    if expected_selector and html and not err:
        try:
            res = extract_css(html, selectors={"probe": expected_selector}, url=target_url)
            extracted = list(res.get("probe") or []) if isinstance(res, dict) else []
        except Exception as exc:
            extract_err = f"extractor_error: {type(exc).__name__}: {exc}"
            extracted = []

    sub_ok = (not expected_substring) or (expected_substring.lower() in md.lower())
    need_selector = bool(expected_selector) and (not is_edge_md)
    sel_ok = (not extract_err) and sub_ok and (bool(extracted) if need_selector else len(md.strip()) >= 40)
    probe_ok = http_ok and sel_ok
    probe_bucket = "" if probe_ok else classify_probe_failure(
        status=status,
        html=html,
        markdown=md,
        error=err,
        selector_empty=not sel_ok,
        schema_invalid=bool(extract_err),
    )
    checks.append({
        "name": "http_distill_selector",
        "url": target_url,
        "ok": probe_ok,
        "bucket": probe_bucket,
        "status": status,
        "engine": eng,
        "markdown_chars": len(md),
        "selector_hits": extracted[:3],
        "error": err or extract_err,
    })
    if probe_bucket:
        buckets[probe_bucket].append("http_distill_selector")

    return {
        "ok": all(c["ok"] for c in checks),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "buckets": buckets,
        "checks": checks,
    }
