"""L2 unified SSRF-safe `fetch()` router: RFC 9309 robots.txt, RFC 9111 hishel cache, WAF challenge detection, domain affinity, single-truth archive blob, and Tailnet offload."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from wsc.fetch.browser_ego import fetch_ego
from wsc.fetch.browsers_crawl import fetch_crawl4ai
from wsc.fetch.browsers_fast import fetch_cf, fetch_obscura, fetch_pinchtab
from wsc.fetch.browsers_stealth import fetch_camoufox, fetch_cloakbrowser, fetch_scrapling
from wsc.fetch.distill import assess_text_quality, is_waf_challenge_shell
from wsc.fetch.http import fetch_http, fetch_robots_raw, fetch_wreq
from wsc.kernel.archive import store_markdown_blob, write_response
from wsc.kernel.cache import check_robots_txt, get_preferred_engine, record_domain_affinity
from wsc.kernel.models import Page
from wsc.kernel.net_guard import NetGuardError, scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled
from wsc.kernel.tailnet import tailnet_fetch_remote


def _attach_archive_sha(page: Page, *, archive: bool) -> Page:
    if "encoding_source" not in page.meta:
        assess_text_quality(page)
    if archive and page.ok() and page.markdown and not os.environ.get("PYTEST_CURRENT_TEST"):
        ref = store_markdown_blob(page.markdown)
        if ref:
            page.body_sha = ref
            page.meta["archive_ref"] = ref
    return page


def _maybe_record_warc(page: Page, record_warc: Path | None) -> Page:
    """Persist WARC record for explicit non-HTTP engines when requested and fail loudly on write errors."""
    if record_warc is None or page.meta.get("warc_recorded") is not None:
        return page
    if not page.ok():
        return page
    raw_body = page.html or page.markdown or page.text
    ctype = "text/html; charset=utf-8" if page.html else str(page.meta.get("content_type") or "text/markdown; charset=utf-8")
    try:
        written = write_response(
            record_warc,
            url=page.url,
            status=page.status or 200,
            body=raw_body.encode("utf-8", errors="replace"),
            headers={"Content-Type": ctype},
        )
        page.meta["warc_recorded"] = written is not None
        if written is None:
            page.meta["warc_error"] = "warc_io module disabled"
            page.error = "warc_write_failed: warc_io module disabled"
    except Exception as wexc:
        page.meta["warc_recorded"] = False
        page.meta["warc_error"] = scrub_credentials(f"{type(wexc).__name__}: {wexc}")
        page.error = scrub_credentials(f"warc_write_failed: {type(wexc).__name__}: {wexc}")
    return page


def _try_shadow_replay(
    clean_url: str,
    *,
    timeout: float,
    proxy: str | None = None,
    private: bool = False,
    use_cache: bool = True,
    record_warc: Path | None = None,
    exact_path: bool = False,
) -> Page:
    import json as _json
    from wsc.fetch.shadow_api import replay_shadow_api

    res = replay_shadow_api(
        clean_url,
        timeout=timeout,
        proxy=proxy,
        private=private,
        use_cache=use_cache,
        record_warc=record_warc,
        exact_path=exact_path,
    )
    json_parsed = bool(res.get("json_parsed", res.get("data") is not None))
    data = res.get("data")
    md = _json.dumps(data, ensure_ascii=False, indent=2) if json_parsed else str(res.get("raw_preview") or "")
    return Page(
        url=str(res.get("url") or clean_url),
        status=int(res.get("status") or (200 if res.get("ok") else 0)),
        engine="shadow_api:http_replay",
        markdown=md,
        text=md,
        elapsed_ms=float(res.get("elapsed_ms") or 0.0),
        error="" if res.get("ok") else str(res.get("error") or "shadow_api_replay_failed"),
        meta={"shadow_api_replay": True, "json_parsed": json_parsed},
    )


def fetch(
    url: str,
    *,
    engine: str = "auto",
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    stealth: bool = True,
    private: bool = False,
    use_cache: bool = True,
    respect_robots: bool = False,
    record_warc: Path | None = None,
    archive: bool = True,
    use_gpu_clean: bool = False,
    use_shadow_api: bool = False,
    prefer_html: bool = False,
    exact_url: bool = False,
) -> Page:
    """Unified SSRF-safe entry point with RFC 9111 cache, RFC 9309 robots.txt, domain affinity, explicit proxy/header enforcement, and WAF challenge escalation."""
    if exact_url and (engine != "http" or private or not respect_robots):
        return Page(url=scrub_credentials(url), engine=engine, error="exact_url_requires_public_http_with_robots")
    try:
        clean_url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        return Page(url=scrub_credentials(url), engine=engine, error=scrub_credentials(f"{exc.state}: {exc.reason}"))

    if respect_robots and not private:
        rb = check_robots_txt(clean_url, lambda u: fetch_robots_raw(u, proxy=proxy, timeout=6.0))
        if not rb.get("allowed", True):
            return Page(url=clean_url, status=451, engine="robots_protego", error="disallowed_by_robots_txt", meta={"robots": rb})

    eng = (engine or "auto").strip().lower()
    has_auth = bool(headers and any(k.lower() in {"authorization", "cookie", "x-api-key", "x-auth-token"} for k in headers))
    cache_ok = use_cache and is_module_enabled("cache_watch") and not private and not has_auth and not os.environ.get("PYTEST_CURRENT_TEST")

    if eng == "wreq":
        return _attach_archive_sha(_maybe_record_warc(fetch_wreq(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private, prefer_html=prefer_html), record_warc), archive=archive)
    if eng in {"http", "primp"}:
        return _attach_archive_sha(
            fetch_http(
                clean_url,
                timeout=timeout,
                headers=headers,
                proxy=proxy,
                private=private,
                use_cache=cache_ok,
                record_warc=record_warc,
                use_gpu_clean=use_gpu_clean,
                prefer_html=prefer_html,
                exact_url=exact_url,
            ),
            archive=archive,
        )
    if eng == "obscura":
        return _attach_archive_sha(_maybe_record_warc(fetch_obscura(clean_url, timeout=timeout, stealth=stealth, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng in {"cf", "cf-browser-run"}:
        return _attach_archive_sha(_maybe_record_warc(fetch_cf(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng == "scrapling":
        return _attach_archive_sha(_maybe_record_warc(fetch_scrapling(clean_url, timeout=timeout, stealth=stealth, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng in {"crawl4ai", "c4ai"}:
        return _attach_archive_sha(_maybe_record_warc(fetch_crawl4ai(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private, use_cache=cache_ok), record_warc), archive=archive)
    if eng in {"ego", "ego-lite"}:
        return _attach_archive_sha(_maybe_record_warc(fetch_ego(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng == "pinchtab":
        return _attach_archive_sha(_maybe_record_warc(fetch_pinchtab(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng in {"cloak", "cloakbrowser"}:
        return _attach_archive_sha(_maybe_record_warc(fetch_cloakbrowser(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng == "camoufox":
        return _attach_archive_sha(_maybe_record_warc(fetch_camoufox(clean_url, timeout=timeout, headers=headers, proxy=proxy, private=private), record_warc), archive=archive)
    if eng in {"shadow", "shadow_api"}:
        if headers:
            return Page(url=clean_url, engine="shadow_api:http_replay", error="rejected: shadow replay does not accept arbitrary caller headers")
        return _attach_archive_sha(
            _try_shadow_replay(clean_url, timeout=timeout, proxy=proxy, private=private, use_cache=cache_ok, record_warc=record_warc, exact_path=False),
            archive=archive,
        )

    if use_shadow_api and not headers and not private and not respect_robots:
        sh = _try_shadow_replay(
            clean_url,
            timeout=min(timeout, 12.0),
            proxy=proxy,
            private=private,
            use_cache=cache_ok,
            record_warc=record_warc,
            exact_path=True,
        )
        if sh.ok() and sh.markdown.strip():
            return _attach_archive_sha(sh, archive=archive)

    tried_pref = ""
    if cache_ok and not headers and (pref := get_preferred_engine(clean_url)) in {"obscura", "cf-browser-run", "scrapling", "crawl4ai", "cloakbrowser"}:
        tried_pref = "cf" if pref == "cf-browser-run" else pref
        cand = fetch(
            clean_url,
            engine=pref,
            timeout=timeout,
            headers=headers,
            proxy=proxy,
            stealth=stealth,
            private=private,
            use_cache=False,
            record_warc=record_warc,
            archive=archive,
        )
        if cand.ok() and not is_waf_challenge_shell(cand.status, cand.html, cand.markdown):
            cand.meta["domain_affinity_hit"] = pref
            return cand

    chain: list[dict[str, Any]] = []
    p = fetch_http(
        clean_url,
        timeout=timeout,
        headers=headers,
        proxy=proxy,
        private=private,
        use_cache=cache_ok,
        record_warc=record_warc,
        use_gpu_clean=use_gpu_clean,
        prefer_html=prefer_html,
    )
    if p.meta.get("text_quality"):
        return p  # Unreadable prose is not a reason to try another access path.
    waf_blocked = is_waf_challenge_shell(p.status, p.html, p.markdown)
    if p.ok() and not waf_blocked and len(p.markdown) >= 120:
        return _attach_archive_sha(p, archive=archive)
    chain.append({"engine": p.engine, "status": p.status, "error": p.error, "chars": len(p.markdown), "waf_shell": waf_blocked})

    if not headers:
        for name, fn in (
            ("obscura", lambda: fetch_obscura(clean_url, timeout=timeout, stealth=stealth, proxy=proxy, private=private)),
            ("cf", lambda: fetch_cf(clean_url, timeout=timeout, proxy=proxy, private=private)),
            ("scrapling", lambda: fetch_scrapling(clean_url, timeout=timeout, stealth=stealth, proxy=proxy, private=private)),
            ("crawl4ai", lambda: fetch_crawl4ai(clean_url, timeout=timeout, proxy=proxy, private=private, use_cache=cache_ok)),
            ("cloakbrowser", lambda: fetch_cloakbrowser(clean_url, timeout=timeout, proxy=proxy, private=private)),
        ):
            if name == tried_pref:
                continue
            cand = fn()
            cand_waf = is_waf_challenge_shell(cand.status, cand.html, cand.markdown)
            if cand.ok() and not cand_waf and ((not p.ok() or waf_blocked) or len(cand.markdown) >= len(p.markdown)):
                cand.meta["fallback_chain"] = chain
                if cache_ok:
                    record_domain_affinity(clean_url, cand.engine.split(":", 1)[0])
                return _attach_archive_sha(_maybe_record_warc(cand, record_warc), archive=archive)
            chain.append({"engine": name, "status": cand.status, "error": cand.error, "waf_shell": cand_waf})

        # Optional Tailnet worker offload (e.g., jdcloud-win) when opted-in via WSC_TAILNET_WORKER_URL
        if not private and not proxy and (remote := tailnet_fetch_remote(clean_url, timeout=min(timeout, 25.0))):
            try:
                rem_status = int(remote.get("status") or 200)
            except (TypeError, ValueError):
                rem_status = 0
            rem_url_raw = str(remote.get("url") or clean_url)
            try:
                rem_url, _ = validate_public_url(rem_url_raw, allow_private=False, resolve_dns=False)
            except NetGuardError:
                rem_url = clean_url
            rp = Page(
                url=rem_url,
                status=rem_status,
                engine="tailnet:remote_worker",
                title=str(remote.get("title") or ""),
                markdown=str(remote.get("markdown") or ""),
                text=str(remote.get("markdown") or ""),
                meta={"fallback_chain": chain, "offload": str(remote.get("offload", ""))},
            )
            if rp.ok():
                return _attach_archive_sha(_maybe_record_warc(rp, record_warc), archive=archive)

    p.meta["fallback_chain"] = chain
    if waf_blocked and not p.error:
        p.error = "waf_challenge_shell"
    return _attach_archive_sha(p, archive=archive)
