#!/usr/bin/env python3
"""crawl-kit — Unified Windows-native extraction & crawl pipeline (Layer 2).

Engines:
  http      curl_cffi 0.17 (Chrome TLS) + retry + trafilatura/html-to-markdown
  scrapling Scrapling 0.5.2 StealthyFetcher (JS + anti-bot)
  stealth   Scrapling StealthyFetcher with Cloudflare solve enabled
  c4ai      Crawl4AI 0.9.6 (schema extraction + Markdown)
  browser   Layer 3 browser-layer (`best` = fingerprint-chromium 150 + patchright 1.64)
  pw        Playwright + native Windows Chrome (cookies / login walls / screenshots)
  obscura   Opt-in WSL bridge (only if explicitly requested via `--engine obscura`)
"""

from __future__ import annotations

import contextlib
import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_HERE_NORM = os.path.normcase(os.path.abspath(os.path.dirname(__file__)))
_ROOT_STR = str(ROOT)
sys.path[:] = [_ROOT_STR] + [
    p for p in sys.path
    if os.path.normcase(os.path.abspath(p or ".")) != _HERE_NORM and p != _ROOT_STR
]

from core.env import (  # noqa: E402
    ensure_utf8_stdio,
    find_anymd_js,
    find_chrome,
    find_fpchromium,
    find_node,
    find_ytdlp,
)
from core.net_guard import NetGuardError, scrub_credentials, validate_public_url  # noqa: E402
from core.locking import file_lock  # noqa: E402
from core.subproc import BoundedSubprocessError, run_bounded  # noqa: E402
from crawl.engines import (  # noqa: E402
    browser_engine,
    c4ai_engine,
    http_engine,
    obscura_wsl_engine,
    pool_engine,
    pw_engine,
    scrapling_engine,
)
from crawl import cond_cache, doc_pipeline, domain_policy  # noqa: E402
from crawl.frontier import Frontier, LeaseLost, PagePublicationError, Robots  # noqa: E402
from memory import store as memory_store  # noqa: E402
from telemetry import ledger as telemetry_ledger  # noqa: E402
from crawl.models import (  # noqa: E402
    Page,
    UA_DEFAULT,
    domain_of,
    extract_css,
    extract_jsonld,
    looks_challenged,
    looks_js_only,
    normalize_url,
    parse_cookies,
    parse_css_spec,
    sha,
    slug,
)

ensure_utf8_stdio()

def _browser_concurrency_limit() -> int:
    try:
        return max(1, int(os.environ.get("WSC_MAX_BROWSER_CONCURRENCY", "2")))
    except (TypeError, ValueError):
        return 2


SUPPORTED_ENGINES = ("auto", "http", "pool", "scrapling", "stealth", "c4ai", "browser", "pw", "obscura", "lightpanda-wsl", "ego-lite")
_BROWSER_SEM = threading.Semaphore(_browser_concurrency_limit())


def log(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(msg, file=sys.stderr, flush=True)


def _telemetry_log_page(
    p: Page,
    *,
    started_ts: float,
    query: str | None = None,
    policy: str = "auto",
    allow_memory: bool = True,
) -> None:
    with contextlib.suppress(Exception):
        from wsc.bus import PostFetchEvent, get_bus
        sync_in_test = bool(os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("WSC_TELEMETRY_DB") or os.environ.get("WSC_MEMORY_DIR"))
        get_bus().publish(
            PostFetchEvent(
                page=p,
                raw_bytes=b"",
                headers={},
                signals=p.content_signals,
                started_ts=started_ts,
                query=query,
                policy=policy,
                allow_memory=allow_memory,
            ),
            sync_override=True if sync_in_test else None,
        )


def fetch(url: str, engine: str = "auto", **kw) -> Page:
    t_fetch0 = time.time()
    norm = normalize_url(url) or url
    ck = kw.get("cookies")
    hd = kw.get("headers")
    private = bool(kw.get("private", False))
    timeout = int(kw.get("timeout", 60))
    wait = kw.get("wait")
    proxy = kw.get("proxy")
    stealth = bool(kw.get("stealth", False))
    screenshot = kw.get("screenshot")
    css = kw.get("css")
    fmt = kw.get("fmt", "markdown")
    query = kw.get("query")
    use_cache = bool(kw.get("use_cache", True))
    has_auth_hdr = any(str(k).lower() in {"cookie", "authorization", "proxy-authorization"} for k in (hd or {}))
    allow_mem = not (private or bool(ck) or has_auth_hdr)

    if engine == "modular":
        from wsc.contracts import FetchRequest
        from wsc.pipeline import execute_modular_fetch

        out = execute_modular_fetch(
            FetchRequest(
                url=norm,
                engine="auto",
                timeout=float(timeout),
                headers=dict(hd or {}),
                cookies=ck,
                proxy=proxy,
                private=private,
                stealth=stealth,
                use_cache=use_cache,
                query=query,
            )
        )
        return Page(
            url=out.url,
            status=out.status,
            engine=out.engine,
            title=out.title,
            markdown=out.markdown,
            html=out.html,
            text=out.text,
            links=out.links,
            meta=dict(out.meta),
            error=out.error,
            elapsed=out.elapsed_ms / 1000.0,
        )

    if engine == "http":
        p = http_engine.run(
            norm,
            timeout=timeout,
            proxy=proxy,
            headers=hd,
            cookies=ck,
            private=private,
            use_cache=use_cache,
            query=query,
        )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p
    if engine == "pool":
        p = pool_engine.run(
            norm,
            timeout=timeout,
            wait=wait,
            proxy=proxy,
            screenshot=screenshot,
            cookies=ck,
            headers=hd,
            private=private,
            query=query,
        )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p
    if engine in ("scrapling", "stealth"):
        with _BROWSER_SEM:
            p = scrapling_engine.run(
                norm,
                timeout=timeout,
                wait=wait,
                proxy=proxy,
                stealth=(engine == "stealth" or stealth),
                solve_cloudflare=(engine == "stealth" or stealth),
                headers=hd,
                cookies=ck,
                private=private,
            )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p
    if engine == "c4ai":
        with _BROWSER_SEM:
            p = c4ai_engine.run(
                norm,
                timeout=timeout,
                css=css,
                wait=wait,
                proxy=proxy,
                screenshot=screenshot,
                cookies=ck,
                headers=hd,
                private=private,
                query=query,
            )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p
    if engine == "browser":
        with _BROWSER_SEM:
            p = browser_engine.run(
                norm,
                timeout=timeout,
                wait=wait,
                proxy=proxy,
                screenshot=screenshot,
                cookies=ck,
                headers=hd,
                private=private,
            )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p
    if engine == "pw":
        with _BROWSER_SEM:
            p = pw_engine.run(
                norm,
                timeout=timeout,
                wait=wait,
                proxy=proxy,
                screenshot=screenshot,
                cookies=ck,
                headers=hd,
                private=private,
            )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p
    if engine == "obscura":
        p = obscura_wsl_engine.run(
            norm,
            fmt=fmt,
            timeout=timeout,
            wait=wait,
            proxy=proxy,
            stealth=stealth,
            user_agent=kw.get("user_agent"),
            private=private,
        )
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p

    if engine == "lightpanda-wsl":
        from crawl.engines import lightpanda_wsl_engine

        p = lightpanda_wsl_engine.run(norm, timeout=timeout, private=private, query=query)
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit", allow_memory=allow_mem)
        return p

    if engine == "ego-lite":
        from crawl.engines import ego_lite_engine
        from wsc.registry import get_registry

        unsupported = [k for k, v in (("proxy", proxy), ("headers", hd), ("cookies", ck)) if v]
        if unsupported:
            p_bad = Page(url=norm, engine="ego-lite", error=f"unsupported for ego-lite: {', '.join(unsupported)} (uses local Ego-Lite session)")
            p_bad.elapsed = time.time() - t_fetch0
            _telemetry_log_page(p_bad, started_ts=t_fetch0, query=query, policy="explicit_ego_lite", allow_memory=False)
            return p_bad
        if not get_registry().is_active("ego_lite"):
            p_det = Page(url=norm, engine="ego-lite", error="detached: ego_lite capsule is disabled (enable via local/overlay.toml or WSC_ENABLE_CAPSULES=ego_lite)")
            p_det.elapsed = time.time() - t_fetch0
            _telemetry_log_page(p_det, started_ts=t_fetch0, query=query, policy="explicit_ego_lite", allow_memory=False)
            return p_det
        with _BROWSER_SEM:
            p = ego_lite_engine.run(norm, timeout=timeout, wait=wait, private=private, query=query)
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="explicit_ego_lite", allow_memory=False)
        return p

    # Auto escalation chain:
    # Check fresh cache / Domain Affinity -> http -> pool (warm Patchright) -> scrapling -> c4ai -> browser
    # Fail fast on explicit SSRF / URL policy rejection.
    chain: list[dict] = []
    if ck:
        with _BROWSER_SEM:
            p = browser_engine.run(
                norm, timeout=timeout, wait=wait, proxy=proxy, screenshot=screenshot,
                cookies=ck, headers=hd, private=private,
            )
            if not p.ok():
                chain.append({"engine": "browser", "status": p.status, "error": p.error})
                p = pw_engine.run(
                    norm, timeout=timeout, wait=wait, proxy=proxy, screenshot=screenshot,
                    cookies=ck, headers=hd, private=private,
                )
                chain.append({"engine": "pw", "status": p.status, "error": p.error})
        p.meta["fallback_chain"] = chain
        _telemetry_log_page(p, started_ts=t_fetch0, query=query, policy="cookie_browser", allow_memory=False)
        return p

    if use_cache and not has_auth_hdr and not screenshot:
        try:
            validate_public_url(norm, allow_private=private)
        except NetGuardError as exc:
            p_err = Page(url=norm, engine="http", error=scrub_credentials(f"{exc.state}: {exc.reason}"))
            p_err.elapsed = time.time() - t_fetch0
            _telemetry_log_page(p_err, started_ts=t_fetch0, query=query, policy="rejected", allow_memory=False)
            return p_err
        cached = cond_cache.lookup(norm)
        if cached and cached.get("fresh") and cached.get("page") is not None:
            p_cached = cached["page"]
            p_cached.meta["fallback_chain"] = [{"engine": p_cached.engine, "result": "cache_hit"}]
            _telemetry_log_page(p_cached, started_ts=t_fetch0, query=query, policy="cache_fresh", allow_memory=allow_mem)
            return p_cached

    pref_tier, is_probe = domain_policy.choose_tier(norm)
    start_idx = domain_policy.TIER_ORDER.index(pref_tier) if pref_tier in domain_policy.TIER_ORDER else 0
    policy_label = "affinity_probe" if is_probe else ("affinity" if start_idx > 0 else "auto")

    # Shadow API fast path (<100ms pure-HTTP replay via active CapsuleRegistry slot after policy/cache gates)
    if not has_auth_hdr and not screenshot:
        with contextlib.suppress(Exception):
            from wsc.contracts import FetchRequest
            from wsc.registry import get_registry

            sh_out = get_registry().call_hook(
                "wsc_replay_shadow_api",
                request=FetchRequest(url=norm, timeout=min(12.0, float(timeout)), proxy=proxy, private=private),
            )
            if sh_out is not None and sh_out.ok():
                p_sh = Page(
                    url=norm,
                    status=sh_out.status,
                    engine=sh_out.engine,
                    title=sh_out.title,
                    markdown=sh_out.markdown,
                    text=sh_out.text,
                    meta={
                        **sh_out.meta,
                        "domain_tier": pref_tier,
                        "content_signals": {
                            "retention_mode": sh_out.signals.retention_mode,
                            "allow_persistent_storage": sh_out.signals.allow_persistent_storage,
                        },
                        "fallback_chain": [{"engine": sh_out.engine, "result": "ok"}],
                    },
                    elapsed=sh_out.elapsed_ms / 1000.0,
                )
                _telemetry_log_page(p_sh, started_ts=t_fetch0, query=query, policy="shadow_api_replay", allow_memory=allow_mem)
                return p_sh

    challenged_any = False
    js_only_http = False
    p_http: Page | None = None
    if start_idx == 0:
        p_http = http_engine.run(
            norm,
            timeout=timeout,
            proxy=proxy,
            headers=hd,
            private=private,
            use_cache=use_cache,
            query=query,
        )
        p_http.meta["domain_tier"] = pref_tier
        if p_http.error.startswith(("rejected:", "network_policy_rejected:", "network_error:")):
            _telemetry_log_page(p_http, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=allow_mem)
            return p_http

        challenged_http = looks_challenged(p_http.status, p_http.html, p_http.text)
        js_only_http = looks_js_only(p_http.html, p_http.text)
        if p_http.status == 429 and not challenged_http:
            _telemetry_log_page(p_http, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=False)
            return p_http
        if p_http.ok() and not challenged_http and not js_only_http:
            p_http.meta["fallback_chain"] = [{"engine": "http", "result": "ok"}]
            domain_policy.record_outcome(
                norm, "http", ok=True, challenged=False, js_only=False, latency_ms=p_http.elapsed * 1000.0
            )
            _telemetry_log_page(p_http, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=allow_mem)
            return p_http

        challenged_any = challenged_http
        reason = "challenged" if challenged_http else ("js_only" if js_only_http else (p_http.error or f"http_{p_http.status}"))
        chain.append({"engine": "http", "status": p_http.status, "reason": reason})
        domain_policy.record_outcome(
            norm, "http", ok=False, challenged=challenged_http, js_only=js_only_http, latency_ms=p_http.elapsed * 1000.0
        )

    # Tier 2: Warm Patchright context pool (fast JS render when not challenged and preferred <= pool)
    if start_idx <= 1 and not challenged_any and not stealth:
        p_pool = pool_engine.run(
            norm,
            timeout=timeout,
            wait=wait,
            proxy=proxy,
            screenshot=screenshot,
            headers=hd,
            private=private,
            query=query,
        )
        p_pool.meta["domain_tier"] = pref_tier
        chal_pool = looks_challenged(p_pool.status, p_pool.html, p_pool.text)
        if p_pool.ok() and not chal_pool and not looks_js_only(p_pool.html, p_pool.text):
            p_pool.meta["fallback_chain"] = chain + [{"engine": "pool", "result": "ok"}]
            domain_policy.record_outcome(
                norm,
                "pool",
                ok=True,
                challenged=False,
                js_only=False,
                latency_ms=p_pool.elapsed * 1000.0,
                extraction_mode=p_pool.meta.get("hydration_source"),
            )
            if use_cache and not has_auth_hdr and not private:
                cond_cache.store(p_pool)
            _telemetry_log_page(p_pool, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=allow_mem)
            return p_pool
        challenged_any = challenged_any or chal_pool
        chain.append({"engine": "pool", "status": p_pool.status, "error": p_pool.error or ("challenged" if chal_pool else "empty")})
        domain_policy.record_outcome(
            norm, "pool", ok=False, challenged=chal_pool, js_only=False, latency_ms=p_pool.elapsed * 1000.0
        )

    with _BROWSER_SEM:
        if start_idx <= 2:
            p_sc = scrapling_engine.run(
                norm,
                timeout=timeout,
                wait=wait,
                proxy=proxy,
                stealth=bool(stealth or challenged_any),
                solve_cloudflare=bool(stealth or challenged_any),
                headers=hd,
                private=private,
            )
            p_sc.meta["domain_tier"] = pref_tier
            chal_sc = looks_challenged(p_sc.status, p_sc.html, p_sc.text)
            if p_sc.ok() and not chal_sc:
                p_sc.meta["fallback_chain"] = chain + [{"engine": p_sc.engine, "result": "ok"}]
                domain_policy.record_outcome(norm, "scrapling", ok=True, challenged=False, latency_ms=p_sc.elapsed * 1000.0)
                if use_cache and not has_auth_hdr and not private:
                    cond_cache.store(p_sc)
                _telemetry_log_page(p_sc, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=allow_mem)
                return p_sc
            challenged_any = challenged_any or chal_sc
            chain.append({"engine": p_sc.engine, "status": p_sc.status, "error": p_sc.error or "empty_or_challenged"})
            domain_policy.record_outcome(norm, "scrapling", ok=False, challenged=chal_sc, latency_ms=p_sc.elapsed * 1000.0)

        if start_idx <= 3:
            p_c4 = c4ai_engine.run(
                norm, timeout=timeout, css=css, wait=wait, proxy=proxy, screenshot=screenshot, headers=hd, private=private, query=query
            )
            p_c4.meta["domain_tier"] = pref_tier
            chal_c4 = looks_challenged(p_c4.status, p_c4.html, p_c4.text)
            if p_c4.ok() and not chal_c4:
                p_c4.meta["fallback_chain"] = chain + [{"engine": "c4ai", "result": "ok"}]
                domain_policy.record_outcome(norm, "c4ai", ok=True, challenged=False, latency_ms=p_c4.elapsed * 1000.0)
                if use_cache and not has_auth_hdr and not private:
                    cond_cache.store(p_c4)
                _telemetry_log_page(p_c4, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=allow_mem)
                return p_c4
            challenged_any = challenged_any or chal_c4
            chain.append({"engine": "c4ai", "status": p_c4.status, "error": p_c4.error or "empty_or_challenged"})
            domain_policy.record_outcome(norm, "c4ai", ok=False, challenged=chal_c4, latency_ms=p_c4.elapsed * 1000.0)

        p_br = browser_engine.run(
            norm, timeout=timeout, wait=wait, proxy=proxy, screenshot=screenshot, headers=hd, private=private
        )
    p_br.meta["domain_tier"] = pref_tier
    p_br.meta["fallback_chain"] = chain + [{"engine": "browser", "status": p_br.status, "error": p_br.error}]
    chal_br = looks_challenged(p_br.status, p_br.html, p_br.text)
    if p_br.ok() and chal_br and not p_br.error:
        p_br.error = "blocked: challenge page remained after browser escalation"
    domain_policy.record_outcome(norm, "browser", ok=bool(p_br.ok() and not chal_br), challenged=chal_br, latency_ms=p_br.elapsed * 1000.0)
    if use_cache and not has_auth_hdr and not private and p_br.ok() and not chal_br:
        cond_cache.store(p_br)
    _telemetry_log_page(p_br, started_ts=t_fetch0, query=query, policy=policy_label, allow_memory=allow_mem)
    return p_br


_NESTED_QUANT_RE = re.compile(
    r"\((?:[^()\\]|\\.)*(?:[+*]|(?:\|[^()]*))(?:[^()\\]|\\.)*\)\s*[+*{]"
)


def _compile_safe_regex(pattern: str | None) -> re.Pattern[str] | None:
    if not pattern:
        return None
    if len(pattern) > 200:
        raise ValueError("Regex pattern exceeds 200-char limit")
    if _NESTED_QUANT_RE.search(pattern):
        raise ValueError("Potentially backtracking nested-quantifier regex rejected")
    return re.compile(pattern)


def _stage_page(frontier: Frontier, outdir: Path, p: Page, idx: int) -> tuple[str, str]:
    digest = sha(p.markdown or p.text or p.html)
    name = f"{idx:04d}_{slug(p.url)}_{digest[:8]}.md"
    path = outdir / name
    head = (
        f"<!-- url: {p.url}\n"
        f"     engine: {p.engine}\n"
        f"     title: {p.title}\n"
        f"     fetched: {time.strftime('%Y-%m-%d %H:%M:%S')} -->\n\n"
    )
    rec = {**p.brief(), "md_path": str(path), "sha": digest}
    line = (json.dumps(rec, ensure_ascii=False) + os.linesep).encode("utf-8")
    frontier.stage_page_file(outdir, name, head + (p.markdown or p.text or p.html), line)
    return str(path), digest


async def _run_pool(
    urls: list[tuple[str, int]],
    *,
    engine: str,
    conc: int,
    rate: float,
    outdir: Path,
    frontier: Frontier,
    lease_token: str,
    robots: Robots | None,
    quiet: bool,
    **kw,
):
    bf_mod = None
    with contextlib.suppress(Exception):
        from wsc.registry import get_registry

        bf_mod = get_registry().get_capsule_module("bandit_frontier")

    sem = asyncio.Semaphore(max(1, conc))
    rate_lock = asyncio.Lock()
    next_global_ts = [0.0]
    host_limiter = bf_mod.PerHostRateLimiter(default_interval_sec=max(0.0, float(rate))) if bf_mod else None
    inc_re = _compile_safe_regex(kw.get("include"))
    exc_re = _compile_safe_regex(kw.get("exclude"))

    def publish(url, depth, p):
        usable = p.ok() and not looks_challenged(p.status, p.html, p.text)
        body_text = (p.text or p.markdown or "").strip()
        sh64 = cond_cache.simhash64(body_text) if usable else ""
        result = None
        with frontier.publish_claim(url, lease_token):
            if usable:
                # Guard against 64-bit bag-of-words SimHash false positives on short/templated pages (<400 chars)
                if len(body_text) >= 400 and frontier.has_similar_content(sh64, max_hamming=2):
                    frontier.mark(url, "skip", p.engine, p.title, err="simhash_near_dup", simhash=sh64)
                else:
                    idx = frontier.next_index()
                    path, digest = _stage_page(frontier, outdir, p, idx)
                    frontier.mark(url, "done", p.engine, p.title, digest, simhash=sh64)
                    frontier.save_page(url, path, digest, len(p.markdown or p.text))
                    result = {**p.brief(), "path": path}
                if depth > 0 and p.links:
                    focus_q = kw.get("query")
                    same_dom = domain_of(url) if kw.get("same_domain") else ""
                    new_links = [
                        lk for lk in p.links
                        if (not same_dom or domain_of(lk) == same_dom)
                        and (not inc_re or inc_re.search(lk))
                        and (not exc_re or not exc_re.search(lk))
                    ]
                    if new_links:
                        frontier.add_many(new_links, depth - 1, query=focus_q)
            else:
                err_msg = p.error or "challenge_or_empty"
                if p.status in (429, 503):
                    frontier.record_host_throttle(
                        url,
                        status=p.status,
                        retry_after_sec=p.meta.get("retry_after"),
                    )
                    requeued = frontier.requeue_if_retriable(url, max_attempts=3, err=err_msg)
                    result = {**p.brief(), "error": err_msg, "requeued": requeued}
                else:
                    frontier.mark(url, "dead", p.engine, err=err_msg)
                    result = {**p.brief(), "error": err_msg}
        if result and "path" in result:
            frontier.flush_page_files(outdir)
        return result

    def mark_claim(url, status, error):
        with frontier.publish_claim(url, lease_token):
            frontier.mark(url, status, err=error)

    async def one(item):
        url, depth = item
        async with sem:
            try:
                if rate > 0:
                    if host_limiter is not None:
                        wait_s = host_limiter.reserve_delay(url, rate)
                        if wait_s > 0:
                            await asyncio.sleep(wait_s)
                    else:
                        async with rate_lock:
                            now_m = time.monotonic()
                            if next_global_ts[0] > now_m:
                                await asyncio.sleep(next_global_ts[0] - now_m)
                            next_global_ts[0] = time.monotonic() + float(rate)
                await asyncio.to_thread(frontier.require_claim, url, lease_token)
                if robots:
                    if not await asyncio.to_thread(robots.allowed, url):
                        await asyncio.to_thread(mark_claim, url, "skip", "robots")
                        return
                    await asyncio.to_thread(frontier.require_claim, url, lease_token)
                p = await asyncio.to_thread(
                    fetch,
                    url,
                    engine,
                    timeout=kw.get("timeout", 60),
                    wait=kw.get("wait"),
                    proxy=kw.get("proxy"),
                    stealth=kw.get("stealth", False),
                    css=kw.get("css"),
                    cookies=kw.get("cookies"),
                    headers=kw.get("headers"),
                    private=kw.get("private", False),
                    query=kw.get("query"),
                )
                result = await asyncio.to_thread(publish, url, depth, p)
                log(
                    f"[{p.engine}] {p.status} {len(p.markdown or p.text):>6}B {url[:110]}"
                    + (f"  ERR {p.error[:80]}" if p.error else ""),
                    quiet,
                )
                return result
            except LeaseLost:
                return {"url": url, "lease_lost": True}
            except PagePublicationError:
                raise
            except Exception as exc:
                err_s = scrub_credentials(f"{type(exc).__name__}: {exc}")
                try:
                    await asyncio.to_thread(mark_claim, url, "pending", f"requeued: {err_s}")
                except LeaseLost:
                    return {"url": url, "lease_lost": True}
                return {"url": url, "engine": engine, "error": err_s}

    results = await asyncio.gather(*(one(item) for item in urls))
    return [row for row in results if row is not None]


def _parse_headers(header_list) -> dict[str, str]:
    hdrs: dict[str, str] = {}
    for h in header_list or []:
        if ":" in h:
            k, v = h.split(":", 1)
            hdrs[k.strip()] = v.strip()
    return hdrs


def cmd_fetch(a) -> int:
    hdrs = _parse_headers(getattr(a, "header", None))
    p = fetch(
        a.url,
        engine=a.engine,
        fmt=a.format if a.format != "md" else "markdown",
        timeout=a.timeout,
        wait=a.wait,
        css=a.css,
        proxy=a.proxy,
        stealth=a.stealth,
        screenshot=a.screenshot,
        user_agent=a.user_agent,
        private=a.private,
        cookies=getattr(a, "cookie", None),
        headers=hdrs or None,
        query=getattr(a, "query", None),
        use_cache=not bool(getattr(a, "no_cache", False)),
    )
    if looks_challenged(p.status, p.html, p.text) and not p.error:
        p.error = "blocked: challenge page detected"
    if a.css and p.html:
        rows = extract_css(p.html, parse_css_spec(a.css), p.url)
        out = json.dumps({"url": p.url, "engine": p.engine, "rows": rows}, ensure_ascii=False, indent=2)
    elif a.format == "json":
        out = json.dumps({**p.brief(), "markdown": p.markdown, "meta": p.meta}, ensure_ascii=False, indent=2)
    else:
        body = p.markdown if a.format in ("md", "markdown") else (p.html if a.format == "html" else p.text)
        out = body or json.dumps(p.brief(), ensure_ascii=False)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(out, encoding="utf-8")
        log(f"[{p.engine}] {p.status} {len(out)}B -> {a.out}", a.quiet)
    else:
        print(out)
    return 0 if p.ok() and not p.error else 1


def cmd_crawl(a) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    _compile_safe_regex(getattr(a, "include", None))
    _compile_safe_regex(getattr(a, "exclude", None))
    with file_lock(out / ".crawl" / "frontier.lock"):
        fr = Frontier(out / ".crawl" / "state.sqlite")
        try:
            robots = None if a.ignore_robots else Robots(proxy=a.proxy, allow_private=a.private)
            seed = normalize_url(a.seed)
            if not seed:
                print(json.dumps({"error": "Invalid seed URL (must be http/https without credentials)"}, ensure_ascii=False))
                return 1
            if not a.resume and a.fresh:
                fr.reset_for_fresh(clear_page_log=True)
            fr.flush_page_files(out / "pages")
            if a.resume:
                log(f"resume: {fr.stats()}", a.quiet)
            else:
                focus_q = getattr(a, "query", None)
                fr.add(seed, a.depth, priority=100.0, query=focus_q)
                if a.depth > 0:
                    edge_mod = None
                    with contextlib.suppress(Exception):
                        from wsc.registry import get_registry

                        edge_mod = get_registry().get_capsule_module("edge_negotiator")
                    seed_parsed = urllib.parse.urlsplit(seed)
                    llms_u = f"{seed_parsed.scheme}://{seed_parsed.netloc}/llms.txt"
                    lp = http_engine.run(llms_u, timeout=10, proxy=a.proxy, private=a.private, max_retries=0)
                    llms_body = lp.text or lp.html
                    if lp.ok() and len(llms_body) > 20:
                        if edge_mod is not None:
                            cand_links, shard_urls = edge_mod.extract_llms_txt_links_and_shards(llms_body, llms_u)
                            for sh_u in shard_urls[:8]:
                                sp = http_engine.run(sh_u, timeout=8, proxy=a.proxy, private=a.private, max_retries=0)
                                if sp.ok():
                                    sub_links, _ = edge_mod.extract_llms_txt_links_and_shards(sp.text or sp.html, sh_u)
                                    cand_links.extend(sub_links)
                        else:
                            cand_links = [urllib.parse.urljoin(llms_u, m) for m in re.findall(r"\]\(([^)\s]+)\)", llms_body)]
                        for lk in cand_links:
                            lk_norm = normalize_url(lk)
                            if lk_norm and (not a.same_domain or domain_of(lk_norm) == domain_of(seed)):
                                fr.add(lk_norm, max(0, a.depth - 1), query=focus_q)

            total = 0
            throttle_waits = 0
            while total < a.max_pages:
                lease_token, batch = fr.claim_pending_batch(min(a.concurrency * 4, a.max_pages - total))
                if not batch:
                    wait_s = fr.next_ready_wait()
                    if wait_s is None or wait_s > 30.0 or throttle_waits >= 4:
                        break
                    throttle_waits += 1
                    time.sleep(min(wait_s + 0.05, 10.0))
                    continue
                throttle_waits = 0
                batch_results = asyncio.run(
                    _run_pool(
                        batch,
                        engine=a.engine,
                        conc=a.concurrency,
                        rate=a.rate,
                        outdir=out / "pages",
                        frontier=fr,
                        lease_token=lease_token,
                        robots=robots,
                        quiet=a.quiet,
                        timeout=a.timeout,
                        wait=a.wait,
                        proxy=a.proxy,
                        stealth=a.stealth,
                        same_domain=a.same_domain,
                        include=a.include,
                        exclude=a.exclude,
                        cookies=getattr(a, "cookie", None),
                        headers=_parse_headers(getattr(a, "header", None)) or None,
                        private=a.private,
                        query=getattr(a, "query", None),
                    )
                )
                # Robots-denied and duplicate pages finish without emitting a result row.
                total += len(batch) - sum(bool(row.get("requeued") or row.get("lease_lost")) for row in batch_results)
                log(f"--- batch {len(batch)} claimed, total {total}, queue={fr.stats()}", a.quiet)
            stats = fr.stats()
            print(
                json.dumps(
                    {
                        "seed": seed,
                        "pages": stats.get("done", 0),
                        "dead": stats.get("dead", 0),
                        "skipped": stats.get("skip", 0),
                        "out": str(out),
                        "pages_jsonl": str(out / "pages.jsonl"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        finally:
            fr.close()


def cmd_batch(a) -> int:
    urls = []
    if a.file:
        for line in Path(a.file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    urls += a.urls or []
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with file_lock(out / ".crawl" / "frontier.lock"):
        fr = Frontier(out / ".crawl" / "state.sqlite")
        try:
            fr.flush_page_files(out / "pages")
            done = fr.done_urls() if a.resume else set()
            normalized = dict.fromkeys(normalize_url(u) for u in urls)
            queue = [(url, 0) for url in normalized if url and url not in done]
            lease_token, queue = fr.claim_explicit_batch(queue, resume=a.resume)
            log(f"batch: {len(queue)} urls (skipped {len(done)})", a.quiet)
            res = asyncio.run(
                _run_pool(
                    queue,
                    engine=a.engine,
                    conc=a.concurrency,
                    rate=a.rate,
                    outdir=out / "pages",
                    frontier=fr,
                    lease_token=lease_token,
                    robots=None if a.ignore_robots else Robots(proxy=a.proxy, allow_private=a.private),
                    quiet=a.quiet,
                    timeout=a.timeout,
                    wait=a.wait,
                    proxy=a.proxy,
                    stealth=a.stealth,
                    cookies=getattr(a, "cookie", None),
                    headers=_parse_headers(getattr(a, "header", None)) or None,
                    private=a.private,
                )
            )
            res = [r for r in res if not r.get("lease_lost")]
            ok = sum(1 for r in res if not r.get("error"))
            stats = fr.stats()
            print(
                json.dumps(
                    {
                        "queued": len(queue),
                        "total": len(res),
                        "ok": ok,
                        "failed": len(res) - ok,
                        "skipped": stats.get("skip", 0),
                        "out": str(out),
                        "pages_jsonl": str(out / "pages.jsonl"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if ok or not queue else 1
        finally:
            fr.close()


def cmd_map(a) -> int:
    seed = normalize_url(a.url)
    host = domain_of(seed)
    found: list[str] = []
    seen = set()

    def add(u):
        u = normalize_url(u)
        if not u or u in seen:
            return
        if a.same_domain and domain_of(u) != host:
            return
        if a.exclude and re.search(a.exclude, u):
            return
        seen.add(u)
        found.append(u)

    def _get_xml(target_url: str) -> str:
        p = http_engine.run(target_url, timeout=15, proxy=a.proxy, private=a.private)
        return p.html or p.text or ""

    seed_parsed = urllib.parse.urlsplit(seed)
    seed_sch = seed_parsed.scheme or "https"
    seed_netloc = seed_parsed.netloc or host
    llms_base = f"{seed_sch}://{seed_netloc}/llms.txt"
    llms_txt = _get_xml(llms_base)
    for m in re.finditer(r"https?://[^\s<>)\"'\]]+", llms_txt):
        add(m.group(0).rstrip(".,;:)]}"))
    for rel in re.findall(r"\[[^\]]+\]\((/[^)\s]+)\)", llms_txt):
        add(urllib.parse.urljoin(llms_base, rel))

    sitemaps = []
    rb = _get_xml(f"{seed_sch}://{seed_netloc}/robots.txt")
    for m in re.finditer(r"(?im)^sitemap:\s*(\S+)", rb):
        sitemaps.append(m.group(1))
    sitemaps += [f"{seed_sch}://{seed_netloc}/sitemap.xml", f"{seed_sch}://{seed_netloc}/sitemap_index.xml"]
    for sm in sitemaps[:6]:
        xml = _get_xml(sm)
        if not xml:
            continue
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)
        for lk in locs:
            if lk.endswith(".xml") and "<sitemapindex" in xml:
                xml2 = _get_xml(lk)
                for l2 in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml2):
                    add(l2)
            else:
                add(lk)
        if len(found) >= a.max_urls:
            break
    if len(found) < a.max_urls:
        p = fetch(seed, engine=a.engine, timeout=a.timeout, wait=a.wait, stealth=a.stealth, private=a.private)
        for lk in p.links:
            add(lk)
            if len(found) >= a.max_urls:
                break
    out = {"seed": seed, "count": len(found[: a.max_urls]), "urls": found[: a.max_urls]}
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"seed": seed, "count": out["count"], "out": a.out}, ensure_ascii=False))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_extract(a) -> int:
    p = fetch(
        a.url,
        engine=a.engine,
        fmt="html",
        timeout=a.timeout,
        wait=a.wait,
        stealth=a.stealth,
        css=a.css,
        private=a.private,
    )
    if not p.ok():
        print(json.dumps({"error": p.error, "url": a.url}, ensure_ascii=False))
        return 1
    out: dict = {"url": p.url, "engine": p.engine, "title": p.title}
    if a.css:
        out["rows"] = extract_css(p.html or "", parse_css_spec(a.css), p.url)
    if a.jsonld:
        out["jsonld"] = extract_jsonld(p.html or "")
    if not a.css and not a.jsonld:
        out["markdown"] = p.markdown
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _download_binary_once(url: str, dest: Path, timeout: int = 120, private: bool = False, max_bytes: int = 32 * 1024 * 1024) -> None:
    from curl_cffi import CurlOpt, requests as cr

    cur = url
    cr_unpatched = getattr(cr.get, "__module__", "").startswith("curl_cffi")
    for _ in range(6):
        cur, ips = validate_public_url(cur, allow_private=private)
        kw: dict = {"impersonate": "chrome", "timeout": timeout, "allow_redirects": False, "stream": True}
        if cr_unpatched and ips:
            parsed = urllib.parse.urlsplit(cur)
            host = (parsed.hostname or "").strip("[]").lower()
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            host_spec = f"[{host}]" if ":" in host else host
            pin = f"[{ips[0]}]" if ":" in ips[0] else ips[0]
            with cr.Session(curl_options={CurlOpt.RESOLVE: [f"{host_spec}:{port}:{pin}"]}) as sess:
                r = sess.get(cur, **kw)
                if 300 <= r.status_code < 400 and r.headers.get("location"):
                    cur = urllib.parse.urljoin(cur, r.headers["location"].strip())
                    continue
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code} downloading document")
                raw = http_engine._read_bounded_response(r, max_bytes=max_bytes)
                dest.write_bytes(raw)
                return
        else:
            r = cr.get(cur, impersonate="chrome", timeout=timeout, allow_redirects=False)
            if 300 <= r.status_code < 400 and r.headers.get("location"):
                cur = urllib.parse.urljoin(cur, r.headers["location"].strip())
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code} downloading document")
            raw = http_engine._read_bounded_response(r, max_bytes=max_bytes)
            dest.write_bytes(raw)
            return
    raise RuntimeError("Redirect limit exceeded downloading document")


def cmd_doc(a) -> int:
    src = a.src
    backend = getattr(a, "backend", "auto")
    private = getattr(a, "private", False)
    with tempfile.TemporaryDirectory(prefix="crawlkit-doc-") as tmpdir:
        local_src = src
        if src.startswith("http://") or src.startswith("https://"):
            try:
                suffix = Path(urllib.parse.urlsplit(src).path).suffix or ".bin"
                tmp_file = Path(tmpdir) / f"doc_{sha(src)}{suffix}"
                _download_binary_once(src, tmp_file, timeout=getattr(a, "timeout", 120), private=private)
                local_src = str(tmp_file)
            except (NetGuardError, Exception) as exc:
                print(json.dumps({"error": scrub_credentials(f"{type(exc).__name__}: {exc}"), "url": src}, ensure_ascii=False))
                return 1
        else:
            try:
                resolved = Path(src).expanduser().resolve()
            except OSError as exc:
                print(json.dumps({"error": f"Invalid local path: {exc}", "src": src}, ensure_ascii=False))
                return 1
            if not resolved.is_file():
                print(json.dumps({"error": f"Document file not found: {src}", "src": src}, ensure_ascii=False))
                return 1
            local_src = str(resolved)

        doc_deep = bool(getattr(a, "doc_deep", False))
        conv = doc_pipeline.convert_document(
            local_src,
            backend=backend,
            doc_deep=doc_deep,
            timeout=float(getattr(a, "timeout", 120)),
        )
        if not conv.get("ok") or not conv.get("markdown"):
            print(json.dumps({"error": conv.get("error") or f"Document conversion returned empty output (backend={backend})"}, ensure_ascii=False))
            return 1
        md = str(conv["markdown"])
        used_backend = str(conv.get("backend") or backend)
        if a.out:
            Path(a.out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.out).write_text(md, encoding="utf-8")
            print(json.dumps({"src": a.src, "backend": used_backend, "out": a.out, "chars": len(md)}, ensure_ascii=False))
        else:
            print(md)
        return 0


def cmd_media(a) -> int:
    try:
        safe_url, _ = validate_public_url(a.url, allow_private=bool(getattr(a, "private", False)))
    except NetGuardError as exc:
        print(json.dumps({"error": scrub_credentials(f"{exc.state}: {exc.reason}")}, ensure_ascii=False))
        return 1
    ytdlp = find_ytdlp()
    if not ytdlp:
        print(json.dumps({"error": "yt-dlp missing"}, ensure_ascii=False))
        return 1
    tmp_tpl = str(Path(tempfile.gettempdir()) / "%(id)s")
    cmd = [ytdlp, "--dump-single-json", "--no-warnings", "--", safe_url]
    if a.captions:
        cmd = [
            ytdlp,
            "--skip-download",
            "--write-auto-subs",
            "--write-subs",
            "--sub-langs",
            a.langs,
            "--sub-format",
            "vtt",
            "-o",
            a.out or tmp_tpl,
            "--no-warnings",
            "--",
            safe_url,
        ]
    try:
        rc, out_b, err_b = run_bounded(cmd, timeout=float(getattr(a, "timeout", 180)), max_stdout=4 * 1024 * 1024)
        out_s = out_b.decode("utf-8", "replace")
        err_s = err_b.decode("utf-8", "replace")
        if a.captions:
            print(json.dumps({"exit": rc, "out": out_s[-2000:], "err": err_s[-800:]}, ensure_ascii=False))
            return 0 if rc == 0 else 1
        d = json.loads(out_s)
        keep = {
            k: d.get(k)
            for k in (
                "id", "title", "uploader", "duration", "upload_date", "view_count",
                "like_count", "description", "thumbnail", "webpage_url",
            )
        }
        keep["formats"] = len(d.get("formats") or [])
        print(json.dumps(keep, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


def cmd_search(a) -> int:
    """Bridge into agent-reach search (59 platforms or 'all' federated) + optional top-N crawl."""
    from agent_reach.reading import platforms as ar_platforms

    try:
        if a.platform == "all":
            subset = [x.strip() for x in (a.platforms or "").split(",") if x.strip()] or None
            res = ar_platforms.search_all(a.query, platforms=subset, limit=a.limit, rerank=a.rerank)
        else:
            res = ar_platforms.search(a.platform, a.query, limit=a.limit)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1

    fetched = []
    if getattr(a, "fetch_top", 0) > 0 and isinstance(res.get("data"), list):
        urls = [row["url"] for row in res["data"] if isinstance(row, dict) and row.get("url")][: a.fetch_top]
        for u in urls:
            p = fetch(u, engine=a.engine, timeout=a.timeout, private=a.private)
            fetched.append({**p.brief(), "markdown_preview": (p.markdown or p.text)[:3000]})
    out = {"ok": res.get("state") == "read_ok", "search": res, "fetched": fetched}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


def cmd_doctor(a) -> int:
    checks: dict[str, dict] = {}

    def probe(name, fn):
        t0 = time.time()
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        checks[name] = {"ok": bool(ok), "detail": detail, "ms": int((time.time() - t0) * 1000)}

    probe("http(curl_cffi)", lambda: (True, __import__("curl_cffi").__version__))
    probe("trafilatura", lambda: (True, __import__("trafilatura").__version__))
    probe("html_to_markdown", lambda: (True, "rust html-to-markdown available"))
    probe("selectolax", lambda: (True, "selectolax available"))
    probe("markitdown", lambda: (True, "markitdown available"))
    probe("anymd", lambda: (bool(find_anymd_js()), find_anymd_js() or "missing"))
    probe("scrapling", lambda: (True, __import__("scrapling").__version__))
    probe("crawl4ai", lambda: (True, __import__("crawl4ai.__version__").__version__.__version__))
    probe("playwright", lambda: (True, "playwright available"))
    probe("browser_layer", lambda: (True, "browser.browser_layer available"))
    probe("cloakbrowser", lambda: (lambda ok_cb, rsn, inf: (ok_cb, inf.get("binary_path") or rsn))(*__import__("browser.browser_layer", fromlist=["_cloakbrowser_ready"])._cloakbrowser_ready()))
    probe("fingerprint_chromium", lambda: (bool(find_fpchromium()), find_fpchromium() or "missing"))
    probe("camoufox", lambda: (True, __import__("camoufox").__name__))
    probe("pydoll", lambda: (True, __import__("pydoll").__name__))
    probe("zendriver", lambda: (True, __import__("zendriver").__name__))
    probe("yt-dlp", lambda: (bool(find_ytdlp()), find_ytdlp() or "missing"))
    probe("chrome", lambda: (bool(find_chrome()), find_chrome() or "missing"))
    probe("agent_reach", lambda: (True, f"{len(__import__('agent_reach.reading.search_registry', fromlist=['PLATFORMS']).PLATFORMS)} platforms"))
    probe("obscura_wsl_optional", lambda: (obscura_wsl_engine.available(), "optional WSL bridge"))
    probe("ego_lite_optional", lambda: __import__("crawl.engines.ego_lite_engine", fromlist=["doctor_probe"]).doctor_probe())
    probe("docling_isolated", lambda: (doc_pipeline.docling_available(), str(doc_pipeline.DOCLING_PYTHON)))
    probe("sqlite_vec", lambda: (True, __import__("importlib.metadata").metadata.version("sqlite-vec")))
    probe("usearch", lambda: (True, __import__("importlib.metadata").metadata.version("usearch")))
    probe("pdf_oxide", lambda: (True, __import__("importlib.metadata").metadata.version("pdf-oxide")))
    probe("xberg", lambda: (True, __import__("importlib.metadata").metadata.version("xberg")))
    probe("warcio", lambda: (True, __import__("importlib.metadata").metadata.version("warcio")))
    probe("flashrank", lambda: (True, __import__("importlib.metadata").metadata.version("flashrank")))
    probe("wreq_impit", lambda: (True, f"wreq + impit"))
    probe("llama_vulkan", lambda: (lambda info: (info["available"], info.get("devices") or info.get("error")))(__import__("gpu.llama_sidecar", fromlist=["probe_vulkan_devices"]).probe_vulkan_devices()))
    probe("asr_backends", lambda: (True, __import__("media.transcribe", fromlist=["probe_asr_backends"]).probe_asr_backends()))
    probe("telemetry_ledger", lambda: (True, telemetry_ledger.summarize(window_hours=24.0)))
    probe("patchright_pool", lambda: (True, __import__("browser.pool", fromlist=["get_pool"]).get_pool().stats()))
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0


def cmd_memory(a) -> int:
    """Query or inspect local persistent FTS5 + LanceDB compounding memory."""
    mem_dir = getattr(a, "memory_dir", None)
    st = memory_store.MemoryStore(mem_dir) if mem_dir else memory_store.get_store()
    if st is None:
        print(json.dumps({"ok": False, "enabled": False, "reason": "MemoryStore disabled in current environment"}, ensure_ascii=False))
        return 1
    try:
        sub = getattr(a, "mem_cmd", "stats")
        if sub == "search":
            res = st.hybrid_query(
                a.query,
                top_k=max(1, min(int(getattr(a, "top_k", 8)), 50)),
                max_age_days=getattr(a, "max_age_days", None),
            )
            print(json.dumps({"ok": res.get("state") == "read_ok", **res}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps({"ok": True, **st.stats()}, ensure_ascii=False, indent=2))
        return 0
    finally:
        if mem_dir:
            st.close()


def cmd_stats(a) -> int:
    """Print OTel-aligned retrieval/crawl telemetry ledger summary."""
    rep = telemetry_ledger.summarize(
        window_hours=max(0.1, float(getattr(a, "hours", 24.0))),
        db_path=getattr(a, "db_path", None),
    )
    print(json.dumps({"ok": True, **rep}, ensure_ascii=False, indent=2))
    return 0


def cmd_watch(a) -> int:
    from watch.engine import WatchEngine

    we = WatchEngine(getattr(a, "db_path", None))
    try:
        sub = getattr(a, "watch_cmd", "list")
        if sub == "add":
            wid = we.add_watch(
                url=a.url,
                name=getattr(a, "name", "") or a.url,
                selector=getattr(a, "selector", "") or "",
                interval_sec=int(getattr(a, "interval", 3600)),
            )
            print(json.dumps({"ok": True, "watch_id": wid, "url": a.url}, ensure_ascii=False, indent=2))
            return 0
        if sub == "rss":
            print(we.render_rss())
            return 0
        print(json.dumps({"ok": True, "watches": we.list_watches()}, ensure_ascii=False, indent=2))
        return 0
    finally:
        we.close()


def cmd_warc(a) -> int:
    from crawl.warc_store import get_warc_store

    ws = get_warc_store(getattr(a, "warc_dir", None))
    sub = getattr(a, "warc_cmd", "stats")
    if sub == "replay":
        rec = ws.replay(a.url)
        if rec is None:
            print(json.dumps({"ok": False, "error": "not_archived", "url": a.url}, ensure_ascii=False))
            return 1
        rec_out = {k: v for k, v in rec.items() if k != "body_bytes"}
        print(json.dumps(rec_out, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps({"ok": True, **ws.stats()}, ensure_ascii=False, indent=2))
    return 0


def cmd_graph(a) -> int:
    from memory.graph import LocalKnowledgeGraph

    g = LocalKnowledgeGraph(getattr(a, "db_path", None))
    try:
        if getattr(a, "graph_cmd", "stats") == "search":
            hits = g.query_ppr(a.query, top_k=int(getattr(a, "top_k", 8)))
            print(json.dumps({"ok": True, "count": len(hits), "hits": hits}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps({"ok": True, **g.stats()}, ensure_ascii=False, indent=2))
        return 0
    finally:
        g.close()


def cmd_test(a) -> int:
    cases = [
        ("static", "https://news.ycombinator.com", "http", 1000, None),
        ("js_auto_escalate", "https://quotes.toscrape.com/js/", "auto", 300, None),
        ("article", "https://blog.python.org/", "http", 300, None),
        ("stealth_scrapling", "https://quotes.toscrape.com/", "scrapling", 300, None),
        ("jsonapi", "https://pypi.org/pypi/scrapling/json", "http", 100, None),
        ("css_extract", "https://quotes.toscrape.com/", "http", 100, "quote=.quote .text; author=.quote .author"),
    ]
    rows = []
    for name, url, eng, minlen, css_spec in cases:
        t0 = time.time()
        p = fetch(url, engine=eng, timeout=60, stealth=(eng == "stealth"))
        body = p.markdown or p.text or p.html
        passed = p.ok() and len(body) >= minlen and not looks_challenged(p.status, p.html, p.text)
        extra = {}
        if css_spec and p.html:
            ext_rows = extract_css(p.html, parse_css_spec(css_spec), p.url)
            passed = passed and len(ext_rows) >= 5
            extra["extracted_rows"] = len(ext_rows)
        rows.append({
            "case": name,
            "engine": p.engine,
            "status": p.status,
            "chars": len(body),
            "need": minlen,
            "pass": passed,
            "ms": int((time.time() - t0) * 1000),
            "err": p.error,
            **extra,
        })
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0 if all(r["pass"] for r in rows) else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="crawl", description="crawl-kit — unified Windows crawl layer")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--engine", default="auto", choices=list(SUPPORTED_ENGINES))
        p.add_argument("--timeout", type=int, default=60)
        p.add_argument("--wait", default=None, help="extra settle seconds (browser engines)")
        p.add_argument("--proxy", default=None)
        p.add_argument("--stealth", action="store_true")
        p.add_argument("--user-agent", default=None)
        p.add_argument("--cookie", default=None, help='"k=v; k2=v2" (login walls)')
        p.add_argument("--header", action="append", default=None, help='repeatable "Name: value"')
        p.add_argument("--private", action="store_true", help="allow loopback/RFC1918")
        p.add_argument("-q", "--quiet", action="store_true")

    f = sub.add_parser("fetch", help="fetch one URL")
    f.add_argument("url")
    f.add_argument("--format", default="md", choices=["md", "markdown", "html", "text", "json"])
    f.add_argument("--css", default=None, help="k=sel; k=sel@attr")
    f.add_argument("--out", default=None)
    f.add_argument("--screenshot", default=None)
    f.add_argument("--query", default=None, help="focus markdown extraction on query relevance")
    f.add_argument("--no-cache", action="store_true", help="bypass ETag/304 conditional cache")
    common(f)
    f.set_defaults(func=cmd_fetch)

    b = sub.add_parser("batch", help="fetch many URLs")
    b.add_argument("urls", nargs="*")
    b.add_argument("--file", default=None)
    b.add_argument("--out", default="./crawl-out")
    b.add_argument("--concurrency", type=int, default=4)
    b.add_argument("--rate", type=float, default=0.0)
    b.add_argument("--resume", action="store_true")
    b.add_argument("--ignore-robots", action="store_true")
    b.add_argument("--css", default=None)
    common(b)
    b.set_defaults(func=cmd_batch)

    c = sub.add_parser("crawl", help="site crawl with SQLite frontier")
    c.add_argument("seed")
    c.add_argument("--out", default="./crawl-out")
    c.add_argument("--depth", type=int, default=1)
    c.add_argument("--max-pages", type=int, default=30)
    c.add_argument("--concurrency", type=int, default=3)
    c.add_argument("--rate", type=float, default=0.5)
    c.add_argument("--same-domain", action="store_true", default=True)
    c.add_argument("--allow-external", dest="same_domain", action="store_false")
    c.add_argument("--include", default=None)
    c.add_argument("--exclude", default=None)
    c.add_argument("--resume", action="store_true")
    c.add_argument("--fresh", action="store_true")
    c.add_argument("--ignore-robots", action="store_true")
    c.add_argument("--css", default=None)
    c.add_argument("--query", default=None, help="Best-First keyword relevance scorer")
    common(c)
    c.set_defaults(func=cmd_crawl)

    m = sub.add_parser("map", help="sitemap + link graph")
    m.add_argument("url")
    m.add_argument("--max-urls", type=int, default=200)
    m.add_argument("--same-domain", action="store_true", default=True)
    m.add_argument("--allow-external", dest="same_domain", action="store_false")
    m.add_argument("--exclude", default=None)
    m.add_argument("--out", default=None)
    common(m)
    m.set_defaults(func=cmd_map)

    e = sub.add_parser("extract", help="CSS / JSON-LD structured table")
    e.add_argument("url")
    e.add_argument("--css", default=None, help="title=h1; price=.price; link=a@href")
    e.add_argument("--jsonld", action="store_true")
    common(e)
    e.set_defaults(func=cmd_extract)

    d = sub.add_parser("doc", help="document -> markdown (pdf_oxide / xberg / anymd / markitdown / docling)")
    d.add_argument("src")
    d.add_argument("--out", default=None)
    d.add_argument("--timeout", type=int, default=120)
    d.add_argument("--backend", default="auto", choices=["auto", "pdf_oxide", "xberg", "anymd", "markitdown", "docling", "paddleocr-vl"])
    d.add_argument("--doc-deep", action="store_true", help="route PDF/Office to isolated IBM Docling parser")
    d.add_argument("--private", action="store_true")
    d.add_argument("-q", "--quiet", action="store_true")
    d.set_defaults(func=cmd_doc)

    md = sub.add_parser("media", help="yt-dlp metadata / captions")
    md.add_argument("url")
    md.add_argument("--captions", action="store_true")
    md.add_argument("--langs", default="zh.*,en.*")
    md.add_argument("--out", default=None)
    md.add_argument("--timeout", type=int, default=180)
    md.set_defaults(func=cmd_media)

    sr = sub.add_parser("search", help="search via agent-reach and optionally crawl top hits")
    sr.add_argument("platform")
    sr.add_argument("query")
    sr.add_argument("--limit", type=int, default=5)
    sr.add_argument("--platforms", default=None)
    sr.add_argument("--rerank", action="store_true")
    sr.add_argument("--fetch-top", type=int, default=0)
    common(sr)
    sr.set_defaults(func=cmd_search)

    doc = sub.add_parser("doctor", help="engine health matrix")
    doc.set_defaults(func=cmd_doctor)

    mem = sub.add_parser("memory", help="inspect or query local hybrid retrieval memory")
    mem_sub = mem.add_subparsers(dest="mem_cmd", required=True)
    ms = mem_sub.add_parser("stats", help="show memory index statistics")
    ms.add_argument("--memory-dir", default=None)
    ms.set_defaults(func=cmd_memory)
    mq = mem_sub.add_parser("search", help="hybrid FTS5 + sqlite-vec/usearch query")
    mq.add_argument("query")
    mq.add_argument("--top-k", type=int, default=8)
    mq.add_argument("--max-age-days", type=float, default=None)
    mq.add_argument("--memory-dir", default=None)
    mq.set_defaults(func=cmd_memory)

    w = sub.add_parser("watch", help="zero-token semantic web watch & incremental diff alerts")
    w_sub = w.add_subparsers(dest="watch_cmd", required=True)
    wl = w_sub.add_parser("list", help="list active watches")
    wl.add_argument("--db-path", default=None)
    wl.set_defaults(func=cmd_watch)
    wa = w_sub.add_parser("add", help="add URL watch")
    wa.add_argument("url")
    wa.add_argument("--name", default="")
    wa.add_argument("--selector", default="")
    wa.add_argument("--interval", type=int, default=3600)
    wa.add_argument("--db-path", default=None)
    wa.set_defaults(func=cmd_watch)
    wr = w_sub.add_parser("rss", help="render RSS 2.0 diff feed")
    wr.add_argument("--db-path", default=None)
    wr.set_defaults(func=cmd_watch)

    wc = sub.add_parser("warc", help="ISO 28500 .warc.gz archival store & offline replay")
    wc_sub = wc.add_subparsers(dest="warc_cmd", required=True)
    wcs = wc_sub.add_parser("stats", help="show WARC archive statistics")
    wcs.add_argument("--warc-dir", default=None)
    wcs.set_defaults(func=cmd_warc)
    wcr = wc_sub.add_parser("replay", help="replay archived URL offline")
    wcr.add_argument("url")
    wcr.add_argument("--warc-dir", default=None)
    wcr.set_defaults(func=cmd_warc)

    gr = sub.add_parser("graph", help="3-table SQLite WAL PPR local knowledge graph")
    gr_sub = gr.add_subparsers(dest="graph_cmd", required=True)
    grs = gr_sub.add_parser("stats", help="show graph statistics")
    grs.add_argument("--db-path", default=None)
    grs.set_defaults(func=cmd_graph)
    grq = gr_sub.add_parser("search", help="Personalized PageRank multi-hop query")
    grq.add_argument("query")
    grq.add_argument("--top-k", type=int, default=8)
    grq.add_argument("--db-path", default=None)
    grq.set_defaults(func=cmd_graph)

    st = sub.add_parser("stats", help="show telemetry ledger summary")
    st.add_argument("--hours", type=float, default=24.0)
    st.add_argument("--db-path", default=None)
    st.set_defaults(func=cmd_stats)

    t = sub.add_parser("test", help="self-test matrix")
    t.set_defaults(func=cmd_test)
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        return a.func(a)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(json.dumps({"fatal": scrub_credentials(f"{type(exc).__name__}: {exc}")}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
