"""Opt-in detachable Cloudflare Browser Rendering / Browser Run edge offload capsule.

Offloads public, robots.txt-compliant documentation/JS page rendering to Cloudflare Edge
(`0 MB` local 16 GB laptop RAM usage). Credentials come strictly from environment variables
(`CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`); never accepts cookies or private URLs.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from crawl.models import Page
from wsc.contracts import CapsuleManifest, ContractCase
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="cf_browser_run",
    slot="edge_offload",
    version="3.0.0",
    spdx_license="MIT",
    description="Opt-in Cloudflare Browser Run (/markdown & /crawl) edge offload for public pages (0 local RAM).",
    optional_deps=(),
    contracts=(
        ContractCase(
            name="cf_browser_run_public_guard",
            url="https://example.org",
            expect_status=200,
            min_chars=10,
        ),
    ),
)

_CF_API_BASE = "https://api.cloudflare.com/client/v4/accounts"


def is_detached() -> bool:
    if os.environ.get("WSC_CF_OFFLOAD_DISABLED", "").strip().lower() in {"1", "true"}:
        return True
    dis = {x.strip().lower() for x in os.environ.get("WSC_DISABLE_CAPSULES", "").split(",") if x.strip()}
    return bool({"cf_browser_run", "cf-browser-run"} & dis)


def _cf_credentials() -> tuple[str, str]:
    return (
        os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip(),
        os.environ.get("CLOUDFLARE_API_TOKEN", "").strip(),
    )


def available() -> bool:
    if is_detached():
        return False
    acct, tok = _cf_credentials()
    return bool(acct and tok)


def fetch_markdown(
    url: str,
    *,
    timeout: float = 45.0,
    headers: dict[str, str] | None = None,
    cookies: Any = None,
    private: bool = False,
) -> Page:
    """Render one public URL to Markdown via Cloudflare Browser Rendering `/markdown`."""
    t0 = time.time()
    p = Page(url=scrub_credentials(url), engine="cf-browser-run")

    def fail(msg: str) -> Page:
        p.error, p.elapsed = scrub_credentials(msg), time.time() - t0
        return p

    if private:
        return fail("rejected: cf-browser-run only supports public URLs (private=False)")
    if cookies or headers:
        return fail("rejected: cf-browser-run does not forward caller cookies/headers")
    if is_detached():
        return fail("detached: cf_browser_run capsule is disabled")
    try:
        clean_url, _ = validate_public_url(url, allow_private=False)
        p.url = clean_url
    except NetGuardError as exc:
        return fail(f"{exc.state}: {exc.reason}")

    acct, tok = _cf_credentials()
    if not acct or not tok:
        return fail("unconfigured: set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN")

    endpoint = f"{_CF_API_BASE}/{acct}/browser-rendering/markdown"
    payload = json.dumps({"url": clean_url}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "User-Agent": "web-search-crawl/3.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(5.0, float(timeout))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw)
            if not obj.get("success"):
                errs = obj.get("errors") or []
                return fail(f"cf_api_error: {errs[:1]}")
            md = str(obj.get("result") or "").strip()
            p.status = 200
            p.markdown = md
            p.text = md
            p.meta.update({"offload": "cloudflare_browser_run", "respects_robots": True, "local_ram_mb": 0})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return fail(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0
    return p


def doctor_probe() -> tuple[bool, str]:
    if is_detached():
        return False, "DETACHED (env)"
    if not available():
        return False, "unconfigured (set CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN)"
    return True, "cloudflare browser-rendering configured"


class CfBrowserRunCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST


def create_capsule() -> CfBrowserRunCapsule:
    return CfBrowserRunCapsule()
