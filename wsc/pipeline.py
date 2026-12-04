"""Modular v3.0 Pipeline Orchestrator composing detachable slots via `CapsuleRegistry`.

Flow:
  1. IdentityCoherenceSlot -> major-locked browser headers
  2. EdgeNegotiatorSlot    -> `Accept: text/markdown` & `RSC: 1` negotiation headers
  3. ShadowApiReplaySlot   -> <100ms pure-HTTP replay if route recipe already learned
  4. TransportPoolSlot     -> persistent `wreq` / `primp` / `PinnedAsyncSession` fetch
  5. SinglePassDistiller   -> single-pass Lexbor + Hydration + Rust `html-to-markdown`
  6. AsyncBrowserPoolSlot  -> multi-context CDP + 150ms event settle + WebMCP escalation
  7. AsyncWriteBehindBus   -> batched Telemetry + WARC (`Content-Signal` safe) + Memory + Graph
"""

from __future__ import annotations

import time
from typing import Any

from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from .bus import PostFetchEvent, get_bus
from .contracts import FetchOutcome, FetchRequest
from .registry import CapsuleRegistry, get_registry


def execute_modular_fetch(
    req: FetchRequest,
    *,
    registry: CapsuleRegistry | None = None,
    tls_major: int = 158,
) -> FetchOutcome:
    """Execute a request across active detachable capsules, degrading gracefully if any slot is detached."""
    t0 = time.time()
    reg = registry or get_registry()

    try:
        clean_url, _ = validate_public_url(req.url, allow_private=req.private)
    except NetGuardError as exc:
        return FetchOutcome(
            url=req.url,
            status=0,
            engine="net_guard",
            error=scrub_credentials(f"{exc.state}: {exc.reason}"),
            elapsed_ms=round((time.time() - t0) * 1000.0, 2),
        )

    eff_req = FetchRequest(
        url=clean_url,
        engine=req.engine,
        timeout=req.timeout,
        headers=dict(req.headers),
        cookies=req.cookies,
        proxy=req.proxy,
        private=req.private,
        stealth=req.stealth,
        use_cache=req.use_cache,
        query=req.query,
        prefer_markdown_edge=req.prefer_markdown_edge,
        prefer_rsc_flight=req.prefer_rsc_flight,
    )

    # 1. Shadow API fast path (<100ms zero-browser replay when route template is known)
    if eff_req.engine in ("auto", "shadow") and not eff_req.cookies:
        replayed: FetchOutcome | None = reg.call_hook("wsc_replay_shadow_api", request=eff_req)
        if replayed is not None and replayed.ok():
            _emit_bus(replayed, t0, eff_req, policy="shadow_api_replay")
            return replayed

    # 2. Build coherent TLS/Client-Hints headers + Edge Markdown negotiation headers
    hdrs: dict[str, str] = reg.call_hook("wsc_build_headers", request=eff_req, tls_major=tls_major) or {}
    hdrs.update(eff_req.headers)
    edge_hdrs: dict[str, str] | None = reg.call_hook("wsc_negotiate_edge", request=eff_req, headers=hdrs)
    if edge_hdrs:
        hdrs = edge_hdrs

    # 3. Pooled Async/Rust Transport Slot
    outcome: FetchOutcome | None = None
    if eff_req.engine in ("auto", "http", "wreq", "primp"):
        outcome = reg.call_hook("wsc_fetch_transport", request=eff_req, headers=hdrs)
        if outcome is not None and outcome.ok() and not outcome.markdown and (outcome.html or outcome.raw_bytes):
            distilled: dict[str, Any] | None = reg.call_hook(
                "wsc_distill_html",
                html=outcome.html,
                url=outcome.final_url or outcome.url,
                content_type=outcome.headers.get("content-type", ""),
                query=eff_req.query,
                extra_chunks=None,
            )
            if distilled:
                outcome.title = outcome.title or str(distilled.get("title") or "")
                outcome.markdown = str(distilled.get("markdown") or "")
                outcome.text = str(distilled.get("text") or "")
                outcome.links = list(distilled.get("links") or [])
                outcome.meta.update(distilled.get("meta") or {})

    # 4. Browser Slot escalation when JS-only or explicitly requested
    needs_browser = eff_req.engine in ("pool", "browser") or (
        eff_req.engine == "auto"
        and (outcome is None or not outcome.ok() or bool(outcome.meta.get("needs_browser_upgrade")))
        and not (outcome and outcome.error.startswith(("rejected:", "network_policy_rejected:")))
    )
    if needs_browser:
        br_out: FetchOutcome | None = reg.call_hook("wsc_render_browser", request=eff_req)
        if br_out is not None:
            outcome = br_out

    if outcome is None:
        return FetchOutcome(
            url=clean_url,
            status=0,
            engine="detached",
            error="no_active_slot_handled_request",
            elapsed_ms=round((time.time() - t0) * 1000.0, 2),
        )

    outcome.elapsed_ms = round((time.time() - t0) * 1000.0, 2)
    _emit_bus(outcome, t0, eff_req, policy="modular_v3")
    return outcome


def _emit_bus(outcome: FetchOutcome, started_ts: float, req: FetchRequest, *, policy: str) -> None:
    from crawl.models import Page

    has_auth = bool(req.cookies) or any(
        k.lower() in {"cookie", "authorization", "proxy-authorization"} for k in req.headers
    )
    if not outcome.signals.allow_persistent_storage or "content_signals" not in outcome.meta:
        outcome.meta["content_signals"] = {
            "retention_mode": outcome.signals.retention_mode,
            "allow_persistent_storage": outcome.signals.allow_persistent_storage,
        }
    p = Page(
        url=outcome.url,
        status=outcome.status,
        engine=outcome.engine,
        title=outcome.title,
        markdown=outcome.markdown,
        html=outcome.html,
        text=outcome.text,
        links=outcome.links,
        meta=dict(outcome.meta),
        error=outcome.error,
        elapsed=outcome.elapsed_ms / 1000.0,
    )
    get_bus().publish(
        PostFetchEvent(
            page=p,
            raw_bytes=outcome.raw_bytes,
            headers=outcome.headers,
            signals=outcome.signals,
            started_ts=started_ts,
            query=req.query,
            policy=policy,
            allow_memory=not (req.private or has_auth),
        )
    )
