"""L3 federated search orchestrator (cooperative cancellation without exit hangs, persistent SQLite cache, BanditRouter) & multi-round `deep_research()` (`schema_version=1|2`)."""

from __future__ import annotations

import hashlib
import os
import queue
import re
import threading
import time
from dataclasses import replace
from typing import Any, Callable
from urllib.parse import urlsplit

from wsc.fetch.router import fetch
from wsc.kernel.cache import get_search_cache, set_search_cache
from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled
from wsc.search import directory, standards
from wsc.search.aliases import language_titles, work_locator
from wsc.search.criteria import request_limits
from wsc.search.bandit import BanditRouter
from wsc.search.catalog import resolve_platform
from wsc.search.cognition import Cognition, PURPOSES, text as valid_text
from wsc.search.evidence import task_view
from wsc.search.fusion import candidate_key, fuse_and_deduplicate, keep_identity, preserve_title, rerank
from wsc.search.observation import Observation, _usable, arxiv_version, verify_version
from wsc.search.papers import lookup_title, origin_topic, paper_title
from wsc.search.provenance import declarations
from wsc.search.planning import Decision, ResearchPlan, ResearchRequest, _document_query
from wsc.search.delivery import deliver as _deliver
from wsc.search.editions import ManualEntry
from wsc.search.runtime import ResearchRun, _in_scope, _linked_projects as _linked_projects
from wsc.search.planning import _derive_followup_query as _derive_followup_query  # compatibility
from wsc.search.providers import (
    ProviderRows,
    available_tier0_providers,
    cross_script_context,
    web_project_name,
    repository_matches,
    is_cjk_query,
    matches_site,
    search_arxiv,
    search_ddgs,
    search_github,
    search_public_repositories,
    search_mcporter,
    search_openserp,
    search_platform_cli,
    search_tailnet_searxng,
    target_sites,
)

_BASE_ENGINES = ("tier0", "ddgs", "mcporter", "exa", "openserp", "tailnet", "firstparty")
_BANDIT = BanditRouter()
_OVERLAP_GRACE_SEC = 0.2
_CODE_INTENT_RE = re.compile(
    r"(?<![a-z0-9])(?:github|repo|sdk|cli|library|crate|package|rust|python|typescript|golang|npm|pypi|open[- ]?source|api|framework|lancedb|crawler)(?![a-z0-9])",
    re.I,
)
_PAPER_INTENT_RE = re.compile(
    r"(?<![a-z0-9])(?:paper|arxiv|preprint|transformer|llm|diffusion|theorem|survey|ablation|citation|neural|attention)(?![a-z0-9])|论文",
    re.I,
)


def _cache_key(q: str, plat: str, limit: int, engines: tuple[str, ...]) -> str:
    version = "v10" if "directory" in engines else "v6"
    if "research_pool" in engines:
        version = "v13"
    if plat == "github":
        version = "v14"
    raw = f"{version}|reports2|{q}|{plat}|{int(limit)}|{','.join(engines)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _source_report(rows, accepted):
    rejected = len(rows) - len(accepted)
    state = "usable" if accepted else "off_scope" if rejected else getattr(rows, "state", "unknown")
    report = dict(state=state, accepted=len(accepted), off_scope=rejected, filtered=getattr(rows, "filtered", 0))
    if getattr(rows, "lookups", None):
        report["lookups"] = rows.lookups
    return report


def _retain_candidates(result, grouped, fused):
    """Keep compact provider positions for research only, never page-supplied targets."""
    shown = {candidate_key(url) for hit in result["results"]
             for url in (hit["url"], *hit.get("also_seen_at", ()))}
    pool = {}
    for provider, rows in grouped.items():
        for rank, row in enumerate(rows, 1):
            url = row.get("url", "")
            key = candidate_key(url)
            if not key or key in shown or key in pool or len(url) > 4096:
                continue
            try:
                if scrub_credentials(url) != url or validate_public_url(url, resolve_dns=False)[0] != url:
                    continue
            except ValueError:
                continue
            pool[key] = dict(url=url, title=scrub_credentials(str(row.get("title") or "")[:512]),
                             source=provider, provider_rank=rank)
    result["_pool"] = list(pool.values())
    result["candidates"] = dict(accepted=sum(map(len, grouped.values())), fused=len(fused),
                                displayed=len(result["results"]), retained=len(pool))


def federated_search(
    query: str,
    *,
    platform: str = "web",
    limit: int = 10,
    engines: tuple[str, ...] = _BASE_ENGINES + ("directory",),
    cache_ttl: float = 120.0,
    skip_sources: tuple[str, ...] = (),
    _research_pool: bool = False,
) -> dict[str, Any]:
    """Run parallel OSS + Tier-0 search with Bandit ordering, cooperative subprocess cancellation (zero exit hang), true Per-Source RRF, Rust `rensa`, and RTX Qwen3 rerank."""
    if not is_module_enabled("search_oss"):
        return {"ok": False, "error": "detached: search_oss disabled", "results": []}
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "results": []}

    canon, meta = resolve_platform(platform)
    if canon == "arxiv" and limit > 0 and (version := arxiv_version(q)):
        page = _read_version(version, 12.0)
        hits = [] if not _usable(page) else [{
            "title": page["title"], "url": page["url"], "snippet": "",
            "source": "arxiv", "verified_version": version,
        }]
        return {"ok": bool(hits), "query": q, "platform": canon, "count": len(hits),
                "results": hits, "error": page.get("error", "")}
    index = directory.select_index(q) if canon == "web" and limit > 0 and "directory" in engines else None
    if not index:
        engines = tuple(e for e in engines if e != "directory")
    ckey = _cache_key(q, canon, limit, engines + (("research_pool",) if _research_pool else ()))
    use_disk_cache = not skip_sources and cache_ttl > 0 and not os.environ.get("PYTEST_CURRENT_TEST")
    if use_disk_cache and (cached := get_search_cache(ckey, max_age=cache_ttl)):
        return {**cached, "cached": True}

    sites = target_sites(q)
    reports = {}
    if canon != "web":
        dom = str(meta.get("domain") or "")
        # Native social providers can have alternate domains. A generic
        # fallback, however, must honor the domain it was asked to search.
        def scoped(rows: list[dict[str, Any]], domain: str) -> list[dict[str, Any]]:
            return [r for r in rows if _in_scope(r.get("url", ""), sites)
                    and (not domain or _in_scope(r.get("url", ""), (domain,)))]

        rows = ProviderRows(state="skipped") if canon in skip_sources else search_platform_cli(canon, q, limit)
        raw = scoped(rows, dom if canon == "github" else "")
        reports[canon] = _source_report(rows, raw)
        if (canon == "github" and reports[canon]["state"] == "login_required"
                and "github:public" not in skip_sources):
            rows = search_public_repositories(q, limit)
            raw = scoped(rows, dom)
            reports["github:public"] = _source_report(rows, raw)
        if not raw and reports.get("github:public", {}).get("state") != "restricted":
            site_q = f"site:{dom} {q}" if dom else q
            rows = ProviderRows(state="skipped") if "ddgs" in skip_sources else search_ddgs(site_q, limit)
            raw = scoped(rows, dom)
            reports["ddgs"] = _source_report(rows, raw)
        deduped = fuse_and_deduplicate({canon: raw})
        ranked, rr = rerank(q, deduped, top_k=limit)
        if canon == "github":
            # Reserve one read for a name match even when wrappers describe the use case better.
            lead = next((r for r in ranked if r.get("repo_match") and not r.get("is_fork")), None)
            if lead:
                ranked = [lead, *(r for r in ranked if r is not lead)]
        res = {"ok": True, "query": q, "platform": canon, "source_reports": reports,
               "reranker": rr, "count": len(ranked), "results": ranked}
        if _research_pool:
            _retain_candidates(res, {next(reversed(reports)): raw}, deduped)
        if use_disk_cache and ranked:
            set_search_cache(ckey, res, ttl=cache_ttl)
        return res

    cancel_ev = threading.Event()
    task_map: dict[str, Any] = {}
    if index:
        task_map[directory.SOURCE] = lambda: directory.search_directory(index, q, limit, cancel_ev)
    if "tier0" in engines:
        for tname, tfn in available_tier0_providers():
            task_map[tname] = lambda _fn=tfn: _fn(q, limit)
    # A provider may ignore site:. Filter a bounded pool before the display cut.
    # Only widen the public DDGS and OpenSERP candidate lists, never the read budget.
    depth = max(limit, 10) if sites and limit > 0 else limit
    if "ddgs" in engines:
        task_map["ddgs"] = lambda: search_ddgs(q, depth)
    if "mcporter" in engines:
        task_map["mcporter:open-websearch"] = lambda: search_mcporter(q, limit, "open-websearch.search", cancel_event=cancel_ev)
    if "exa" in engines:
        task_map["mcporter:exa"] = lambda: search_mcporter(q, limit, "exa.web_search_exa", cancel_event=cancel_ev)
    terms = q.split()
    name_hint = web_project_name(terms) if _research_pool and limit >= 2 and not sites and not index else ""
    alternate = q
    if "openserp" in engines:
        # Vary only one existing route. DDGS keeps the original question.
        # Keep explicit syntax and names outside Bing's ten-term window intact.
        if (name_hint.isalpha() and q.isascii() and 3 <= len(terms) <= 10
                and name_hint != terms[0] and "ddgs" in task_map and "ddgs" not in skip_sources):
            alternate = " ".join([name_hint, *(w for w in terms if w != name_hint)])
        engine = "baidu" if re.search(r"[\u3400-\u9fff]", q) else "bing"
        task_map["openserp"] = lambda: search_openserp(alternate, depth, engine=engine, cancel_event=cancel_ev)
    if "tailnet" in engines:
        task_map["tailnet"] = lambda: search_tailnet_searxng(q, limit)
    project = auxiliary = ""
    if "firstparty" in engines:
        project = name_hint
        if _CODE_INTENT_RE.search(q) and (not sites or matches_site("github.com", sites)):
            task_map["firstparty:github"] = lambda: search_github(q, min(limit, 6), cancel_event=cancel_ev, source="firstparty:github")
        elif project.isalpha() and cross_script_context(project, terms):
            # Keep the full query on the original web routes. This parallel,
            # single lookup may contribute only exact, non-fork repositories.
            def names():
                hits = search_github(project, min(limit, 6), cancel_event=cancel_ev, source="firstparty:github")
                rows = [dict(r, selection_reason="project_name") for r in hits
                        if not r.get("is_fork") and repository_matches(r["url"], project)]
                selected = ProviderRows(rows, state="" if hits else getattr(hits, "state", "unknown"),
                                        filtered=len(hits) - len(rows) + getattr(hits, "filtered", 0))
                selected.lookups = [dict(scope="name", hits=len(hits), state=getattr(hits, "state", "unknown"))]
                return selected
            auxiliary = "firstparty:github"
            task_map[auxiliary] = names
        if _PAPER_INTENT_RE.search(q) and (not sites or matches_site("arxiv.org", sites)):
            task_map["firstparty:arxiv"] = lambda: search_arxiv(q, min(limit, 6), cancel_event=cancel_ev)

    for name in skip_sources:
        if name in task_map:
            del task_map[name]
            reports[name] = {"state": "skipped"}
    bucket = "zh" if is_cjk_query(q) else "en"
    ordered_names = _BANDIT.rank_arms(list(task_map.keys()), bucket=bucket)

    grouped, deduped, pending_sources, stop = _collect(task_map, ordered_names, sites, bucket, limit, cancel_ev,
                                                     reports=reports, auxiliary=auxiliary)
    if alternate != q and "openserp" in task_map:
        reports["openserp"]["query_order"] = "name_first"
    ranked, rr = rerank(q, deduped, top_k=limit)
    ranked = preserve_title(q, deduped, ranked)
    if _research_pool and not sites and not index and len(q.split()) > 1:
        ranked = keep_identity(q, project, deduped, ranked, grouped.get(auxiliary, ()),
                                {rows[0]["url"] for k, rows in grouped.items() if rows and k != auxiliary})
    if index:
        # Fusion may have selected another provider's longer snippet.
        matches = {candidate_key(r["url"]): r for r in grouped.get(directory.SOURCE, ())}
        # The general reranker sees a short label, often without the terms
        # in the filename. On open questions preserve its winner and require
        # an exact document name to make room for the original alongside it.
        if matches:
            key, lead = next(iter(matches.items()))
            slot = 0 if sites else 1
            strong = directory.strong_lead(lead, index[1]) if sites else lead["snippet"].casefold() in index[1]
            if strong and slot < limit and not any(candidate_key(r["url"]) == key for r in ranked[:slot + 1]):
                top = next((r for r in [*ranked, *deduped] if candidate_key(r["url"]) == key), lead)
                ranked = [r for r in ranked if candidate_key(r["url"]) != key]
                ranked.insert(slot, top)
                ranked = ranked[:limit]
        for hit in ranked:
            if match := matches.get(candidate_key(hit["url"])):
                hit.update(directory=match["directory"], entry=match["entry"])
    res = {
        "ok": True,
        "query": q,
        "platform": "web",
        "sources": list(grouped),
        "source_reports": reports,
        "pending_sources": pending_sources,
        "stop_reason": stop,
        "reranker": rr,
        "count": len(ranked),
        "results": ranked,
    }
    if _research_pool:
        _retain_candidates(res, grouped, deduped)
    if index:
        res["directory_status"] = ("pending" if directory.SOURCE in pending_sources else
                                   "matched" if matches else "no_usable_match")
    if use_disk_cache and ranked:
        set_search_cache(ckey, res, ttl=cache_ttl)
    return res


def _collect(
    task_map: dict[str, Any], ordered_names: list[str], sites: tuple[str, ...],
    bucket: str, limit: int, cancel_ev: threading.Event, *, reports: dict | None = None, auxiliary: str = "",
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], list[str], str]:
    """Collect in arrival order, sharing one deadline across all sources."""
    # A slow supplier must not hold the client open after cancellation.
    done_q: queue.Queue = queue.Queue()
    if reports is None:
        reports = {}

    def _worker(name: str, fn: Any) -> None:
        t0 = time.perf_counter()
        try:
            raw = fn()
            rows = [r for r in raw if _in_scope(r.get("url", ""), sites)] if sites else raw
            report = _source_report(raw, rows)
        except Exception as exc:
            rows = []
            report = _source_report(ProviderRows.failure(exc), rows)
        done_q.put((name, rows, time.perf_counter() - t0, report))

    for name in ordered_names:
        threading.Thread(target=_worker, args=(name, task_map[name]), daemon=True).start()

    grouped: dict[str, list[dict[str, Any]]] = {}
    supplement = []
    completed_arms: set[str] = set()
    stop = "complete"
    total_hits = 0
    fused = None
    deadline = time.monotonic() + 14.0
    grace = False
    while len(completed_arms) < len(ordered_names):
        if (auxiliary in ordered_names and auxiliary not in completed_arms and grouped
                and len(completed_arms) == len(ordered_names) - 1 and not grace):
            cutoff = time.monotonic() + _OVERLAP_GRACE_SEC
            if cutoff < deadline:
                deadline, grace = cutoff, True
        wait = deadline - time.monotonic()
        try:
            if wait <= 0:
                raise queue.Empty
            name, rows, elapsed, report = done_q.get(timeout=wait)
        except queue.Empty:
            stop = "overlap_cutoff" if grace else "timeout"
            break
        completed_arms.add(name)
        reports[name] = report
        if bucket and not os.environ.get("PYTEST_CURRENT_TEST"):
            _BANDIT.record(name, bucket=bucket, rows=rows, elapsed_sec=elapsed)
        # A supplemental name lookup cannot supply votes or stop the primary search.
        if auxiliary and name == auxiliary:
            supplement = rows
            continue
        if rows:
            grouped[name] = rows
            total_hits += len(rows)
            fused = None
            if len(completed_arms) == len(ordered_names):
                break
            if total_hits >= limit * 2 and len(grouped) >= 2:
                # Only count rows that would actually survive retrieval.
                fused = fuse_and_deduplicate(grouped)
                if len(fused) >= limit * 2:
                    stop = "enough_candidates"
                    break
                # A duplicate-heavy batch earns one bounded opportunity for
                # already running sources. Never reset the clock per reply.
                if not grace:
                    cutoff = time.monotonic() + _OVERLAP_GRACE_SEC
                    if cutoff < deadline:
                        deadline, grace = cutoff, True
    cancel_ev.set()
    pending_sources = [arm for arm in ordered_names if arm not in completed_arms]
    for arm in pending_sources:
        reports[arm] = {"state": "deadline" if stop == "timeout" else "pending"}
    if bucket and stop == "timeout" and not os.environ.get("PYTEST_CURRENT_TEST"):
        for arm in pending_sources:
            _BANDIT.record(arm, bucket=bucket, rows=[], elapsed_sec=14.0)
    if fused is None:
        fused = fuse_and_deduplicate(grouped)
    if supplement:
        grouped[auxiliary] = supplement
        if not fused:
            fused = fuse_and_deduplicate(grouped)
    return grouped, fused, pending_sources, stop


def _read_version(version: str, timeout: float, *, fresh: bool = False) -> dict[str, Any]:
    url = f"https://arxiv.org/abs/{version}"
    page = fetch(url, engine="http", respect_robots=True, timeout=timeout, use_cache=not fresh).to_dict()
    if not _usable(page):
        page["error"] = page.get("error") or "unreadable_version"
    elif not verify_version(page, version, url):
        page["error"] = "unverified_version"
    return page


def _read_candidate(url: str, timeout: float, sites: tuple[str, ...], version: str, platform: str,
                    question: str = "", *, provenance: bool = False, work: str = "",
                    fresh: bool = False, exact: bool = False) -> dict[str, Any]:
    """Perform one bounded read. A link, failed redirect or partial body cannot be evidence."""
    raw = None
    if version:
        page = _read_version(version, timeout, fresh=fresh)
    elif work:
        raw = fetch(url, engine="http", exact_url=True, prefer_html=True, timeout=timeout,
                    respect_robots=True, use_cache=not fresh)
        page = raw.to_dict()
        if _usable(page):
            if page["url"] != url or (page.get("meta") or {}).get("final_url") != url:
                page["error"] = "unverified_final_url"
            elif names := language_titles(url, getattr(raw, "html", ""), work, work=True):
                page["language_titles"] = names
            else:
                page["error"] = "unverified_work_title"
    elif platform == "supplied" or exact:
        raw = fetch(url, engine="http", exact_url=True, timeout=timeout, respect_robots=True, use_cache=not fresh)
        page = raw.to_dict()
        if _usable(page) and (page["url"] != url or page["meta"].get("final_url") != url):
            page["error"] = "unverified_final_url"
    else:
        raw = fetch(url, engine="http" if platform == "github" else "auto",
                    timeout=timeout, respect_robots=True, use_cache=not fresh)
        page = raw.to_dict()
    if not page.get("error") and 300 <= int(page.get("status") or 0) < 400:
        page["error"] = "unresolved_redirect"
    if provenance and _usable(page) and re.fullmatch(
            r"\s*(?:#+\s*)?redirecting[.…]*\s+\[click here if you are not redirected\.?\]"
            r"\([^\n]+\)\s*", page["markdown"], re.I):
        # A static site's placeholder can return HTTP 200. No permission
        # to follow its link or treat the notice as the destination.
        page["error"] = "unresolved_redirect"
    if _usable(page):
        final = (page.get("meta") or {}).get("final_url")
        if not _in_scope(page["url"], sites) or (final and not _in_scope(final, sites)):
            page["error"] = "off_site"
        elif sites and not final and page.get("engine") in {"obscura", "cf-browser-run", "pinchtab", "tailnet:remote_worker"}:
            # These transports can echo the requested URL after a redirect.
            page["error"] = "unverified_final_url"
        else:
            page["url"] = final or page["url"]
            if provenance and final and getattr(raw, "html", ""):
                page["_declarations"] = declarations(final, raw.html)
            if question and final and (names := language_titles(final, getattr(raw, "html", ""), question)):
                page["language_titles"] = names
    return page


def _discover(plan: ResearchPlan, step: Decision, *, fresh: bool) -> dict:
    """Execute exactly one authorised discovery route. Unknown actions fail closed."""
    scope, host = step.sites, step.host
    q, limit = plan.task.question, plan.request.limit
    if step.action == "manual_routes":
        urls = plan.request.manual.routes(scope)[:limit]
        return {"ok": True, "sources": ["firstparty:manual"], "stop_reason": "manual_routes",
                "results": [{"url": url, "source": "firstparty:manual"} for url in urls]}
    if step.action == "supplied":
        return {"ok": True, "sources": ["supplied"], "stop_reason": "supplied",
                "results": [{"url": u, "source": "supplied"} for u in plan.request.sources]}
    elif step.action == "standard":
        return {"ok": True, "sources": ["rfc_editor"], "stop_reason": "identifier",
                "results": [{"url": plan.standard_url, "source": "rfc_editor", "kind": "locator"}]}
    elif step.action == "version":
        # An identifier is a locator until its landing is verified.
        paper = {"url": f"https://arxiv.org/abs/{plan.version}", "source": "arxiv", "kind": "locator"}
        return {"ok": True, "sources": ["arxiv"], "results": [paper], "stop_reason": "identifier"}
    elif step.action == "locator":
        # One fixed lookup inside the existing second round. No page can
        # nominate a URL, no translation is sent to a provider.
        return {"ok": True, "sources": ["wikipedia"], "stop_reason": "work_locator",
                "results": [{"url": plan.locator, "source": "wikipedia", "kind": "locator"}]}
    elif step.action == "paired_indexes":
        # Two fixed catalogs share the ordinary search deadline. Give
        # each a slot even when the other returns many similar entries.
        missing = list(scope)
        cancel = threading.Event()
        topics = plan.task.writer_comparison
        jobs = {h: (lambda h=h, other=other: directory.companion_document(h, other, q, cancel, topics))
                for h, other in (missing, missing[::-1])}
        reports = {}
        groups, _, pending, _ = _collect(jobs, missing, scope, "", limit, cancel, reports=reports)
        docs = [hit for h in missing for hit in groups.get(h, ())]
        return {"ok": True, "results": docs, "sources": list(groups), "source_reports": reports, "pending_sources": pending,
                "directory_status": "matched" if docs else "no_usable_match",
                "stop_reason": "paired_indexes"}
    elif step.action == "reference_index":
        # Substitute a single publisher index for the whole follow-up.
        # No page-provided terms, URLs or fragments go to a search service.
        try:
            docs = directory.cited_documents(host, step.refs, limit, step.heading)
            return {"ok": True, "results": docs, "sources": [directory.SOURCE],
                    "directory_status": "matched" if docs else "no_usable_match",
                    "stop_reason": "reference_index"}
        except Exception:
            return {"ok": False, "error": "directory_unavailable", "stop_reason": "reference_index"}
    elif step.action == "remaining":
        # Exhaust untried sources within this round's budget, without
        # repeating a search or counting the same hits a second time.
        return {"ok": True, "stop_reason": "reused"}
    elif step.action in {"discover", "paper_origin", "document", "alias", "focus", "target", "upstream",
                         "original", "manual", "conditions", "title_context", "project_index", "perspective", "subject_docs"}:
        # Only the initial general search can use the title directory.
        # A cited-document lookup above replaces a whole search round.
        opts = {}
        if (not plan.request.legacy and step.read_limit > 0 and limit > 0 and not host
                and step.action in {"discover", "document", "target", "title_context", "original"}):
            opts["_research_pool"] = True
        # Only suppress unavailable or explicitly restricted routes for this request.
        # Cached failures and unexplained empty lists are not live availability signals.
        blocked = {name for log in plan.task.rounds if not log.get("cached")
                   for name, report in log.get("source_reports", {}).items()
                   if report["state"] in {"unavailable", "restricted"}}
        # The anonymous catalog is only for an explicit first-round GitHub search.
        platform = "github" if step.action == "project_index" else plan.task.platform
        if resolve_platform(platform)[0] == "github" and (step.action != "discover" or plan.task.rounds):
            blocked.add("github:public")
        if step.action == "project_index":
            blocked.add("ddgs")  # Generic web results cannot identify forks in this specialist slot.
        if blocked:
            opts["skip_sources"] = tuple(sorted(blocked))
        if fresh:
            opts["cache_ttl"] = 0
        if (step.action != "discover" or not plan.request.budget or plan.task.target or plan.request.legacy or step.query != q):
            opts["engines"] = ("openserp",) if step.action == "subject_docs" else _BASE_ENGINES
        return federated_search(step.query, platform=platform, limit=limit, **opts)
    raise ValueError("unknown discovery action")


def deep_research(
    query: str,
    *,
    limit: int = 6,
    max_fetch: int | None = None,
    rounds: int = 2,
    schema_version: int = 2,
    timeout: float = 20.0,
    target: str = "",
    platform: str = "web",
    sources: list[str] | None = None,
    track: str | None = None,
    recall: str | None = None,
    check_saved: list[str] | None = None,
    find: str | None = None,
    column: str = "full",
    paper_reader: Callable | None = None,
    max_reads: int | None = None,
    purpose: str | None = None,
    needs: list[str] | None = None,
    angles: list[str] | None = None,
    cognition: Cognition | None = None,
):
    """Return a result or an immediate validation error. Only valid hosted tasks yield steps."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "schema_version": schema_version}
    if max_reads is not None and (type(max_reads) is not int or max_reads < 0):
        return {"ok": False, "error": "invalid_read_limit", "schema_version": schema_version}
    if purpose is not None and purpose not in PURPOSES:
        return {"ok": False, "error": "invalid_purpose", "schema_version": schema_version}
    if check_saved is not None and (not recall or not check_saved):
        return {"ok": False, "error": "saved_check_requires_recall", "schema_version": schema_version}
    for phrases in (needs, check_saved):
        if phrases is not None and (not isinstance(phrases, list) or len(phrases) > 8 or not all(
                valid_text(n, 160) and n.isprintable() for n in phrases)):
            return {"ok": False, "error": "invalid_criteria", "schema_version": schema_version}
    if angles is not None and (not isinstance(angles, list) or len(angles) > 2 or not all(
            valid_text(a, 96) and a.isprintable() and all(w.upper() not in {"AND", "OR", "NOT"}
            and re.fullmatch(r"\w[\w-]*", w) for w in a.split()) for a in angles)):
        return {"ok": False, "error": "invalid_public_angle", "schema_version": schema_version}
    public = tuple(dict.fromkeys(" ".join(a.split()) for a in angles or ()))
    requested = tuple(dict.fromkeys(n.strip() for n in needs or ()))
    if int(schema_version) != 2 and (max_reads is not None or purpose is not None or needs is not None or angles is not None
                                     or cognition and cognition.hosted):
        return {"ok": False, "error": "research_controls_require_v2", "schema_version": schema_version}

    n_rounds = 1 if int(schema_version) <= 1 else max(1, min(int(rounds), 3))
    default_budget = len(sources) if isinstance(sources, list) else 4
    fetch_budget = max(0, int(max_fetch)) if max_fetch is not None else default_budget
    host, ceiling, required_text = "", None, ()
    if int(schema_version) == 2:
        try:
            q, host, ceiling, required_text = request_limits(q)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "schema_version": schema_version}
        if host:
            if not matches_site(host, (host,)) or arxiv_version(q):
                return {"ok": False, "error": "invalid_site_scope", "schema_version": schema_version}
            q = f"site:{host} {q}"
        if max_reads is not None:
            ceiling = max_reads if ceiling is None else min(ceiling, max_reads)
        if ceiling is not None:
            fetch_budget = min(fetch_budget, ceiling)
    search_query = q
    if find is None:
        match = re.fullmatch(r'([^“"]{1,240}?)\s*中?\s*(?:“([^”]+)”|"([^"]+)")\s*在哪一?页[?？]?', q)
        if match and (arxiv_version(match[1].strip()) or paper_title(match[1].strip())):
            q, find = match[1].strip(), match[2] or match[3]
    if required_text and (find is not None or arxiv_version(q)):
        return {"ok": False, "error": "conflicting_body_requirement", "schema_version": schema_version}
    title = None
    pdf_page = None
    if find is not None or column != "full":
        supplied = sources is not None
        title = None if supplied else paper_title(q)
        if (not (supplied or arxiv_version(q) or title) or not isinstance(find, str) or not find.strip()
                or len(find) > 256 or column not in {"left", "right", "full"} or platform != "web" or target
                or schema_version != 2 or limit < (1 if supplied else 2)
                or track is not None or recall is not None):
            return {"ok": False, "error": "invalid_paper_lookup_scope"}
        if title and (limit < 3 or not is_module_enabled("search_oss")):
            return {"ok": False, "error": "paper_directory_requires_search_and_limit_3"}
        if not is_module_enabled("search_oss") or paper_reader is None:
            return {"ok": False, "error": "paper_reader_unavailable"}
        if fetch_budget < (1 if supplied else 2 + int(bool(title))):
            return {"ok": False, "error": "insufficient_read_budget"}
    target = target.strip()
    if platform not in {"web", "github"} or (int(schema_version) <= 1 and (target or platform != "web")):
        return {"ok": False, "error": "unsupported_research_scope", "schema_version": schema_version}
    if target and not re.fullmatch(r"[\w][\w. /+-]{0,149}", target):
        return {"ok": False, "error": "invalid_target", "schema_version": schema_version}
    if platform == "github" and target and not re.fullmatch(r"(?:[\w.-]+/)?[\w.-]+", target, re.ASCII):
        return {"ok": False, "error": "invalid_target", "schema_version": schema_version}
    if target and arxiv_version(q):
        return {"ok": False, "error": "conflicting_version", "schema_version": schema_version}
    version = (arxiv_version(q) if not target and platform == "web" and int(schema_version) > 1
               and limit > 0 and is_module_enabled("search_oss") else "")
    sites = target_sites(q)
    title_query = q if (int(schema_version) > 1 and platform == "web" and not target and not sites
                        and re.fullmatch(r"[^\W_][\w '’·]{1,95}", q)
                        and not re.search(r"\b(?:AND|OR|NOT)\b", q)) else ""
    if platform == "github":
        if any(not matches_site(site, ("github.com",)) for site in sites):
            return {"ok": False, "error": "conflicting_site", "schema_version": schema_version}
        sites = sites or ("github.com",)

    if sources is not None:
        # Explicit sources form a closed pool. Empty, invalid or conflicting
        # requests must never fall through to an online search.
        if (int(schema_version) != 2 or platform != "web" or target or arxiv_version(q)
                or not is_module_enabled("search_oss") or not isinstance(sources, list)
                or not 1 <= len(sources) <= 8):
            return {"ok": False, "error": "invalid_source_scope", "schema_version": schema_version}
        for index, url in enumerate(sources, 1):
            try:
                if (not isinstance(url, str) or len(url) > 4096 or scrub_credentials(url) != url
                        or validate_public_url(url, resolve_dns=False)[0] != url or not _in_scope(url, sites)):
                    raise ValueError
            except ValueError:
                return {"ok": False, "error": "invalid_source", "index": index, "schema_version": schema_version}
        if find:
            pdf = urlsplit(sources[0])
            if (len(sources) != 1 or not pdf.path.casefold().endswith(".pdf")
                    or matches_site(pdf.hostname or "", ("arxiv.org",))
                    or (pdf.fragment and not re.fullmatch(r"page=[1-9][0-9]{0,5}", pdf.fragment))):
                return {"ok": False, "error": "invalid_pdf_source"}
            pdf_page = int(pdf.fragment[5:]) if pdf.fragment else None
            fetch_budget = 1
        platform, n_rounds, title_query = "supplied", 1, ""
        fetch_budget = min(fetch_budget, max(0, limit))

    document, terms = "", ()
    if sites and not target and platform in {"web", "supplied"} and int(schema_version) == 2 and not find:
        reduced = _document_query(q)
        if reduced != q:
            document = next(w for w in reduced.split() if not w.lower().startswith("site:"))
            terms = tuple(dict.fromkeys(w for w in q.split() if w.isalpha()))
            if not (0 < len(terms) <= 12 and all(len(w) <= 64 for w in terms)):
                document, terms = "", ()
    if required_text:
        terms = tuple(dict.fromkeys((*terms, *required_text)))
        title_query = ""
    subject = re.sub(r"(?i)(?:^|\s)site:\S+", "", search_query).strip()
    symbol = subject if (required_text and not target and platform in {"web", "supplied"}
                         and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", subject)) else ""
    if public:
        if (platform != "web" or purpose == "locate" or target or version or find or terms
                or required_text or symbol or n_rounds < 2
                or standards.requested_section(q) or standards.status_hint(q) or origin_topic(q)
                or ManualEntry.parse(subject)):
            return {"ok": False, "error": "invalid_angle_scope", "schema_version": schema_version}
        purpose = purpose or "discover"
    req = ResearchRequest(question=query.strip(), platform=platform, target=target, sites=tuple(sites),
                          limit=limit, rounds=n_rounds, budget=fetch_budget, timeout=timeout,
                          version=version, sources=tuple(sources or ()), schema_version=int(schema_version),
                          track=track, recall=recall, find=find, column=column, paper_title=title, pdf_page=pdf_page,
                          title_query=title_query, document=document, terms=terms,
                          search_query=search_query, read_ceiling=ceiling, strict_host=bool(host),
                          required_text=required_text, symbol=symbol, needs=requested, user_needs=requested, angles=public,
                          manual=ManualEntry.parse(subject) if (int(schema_version) > 1 and not terms and not target
                                  and platform in {"web", "supplied"} and not find and not version) else None)
    saved_terms = tuple(dict.fromkeys(n.strip() for n in check_saved or ()))
    return _execute(req, paper_reader, cognition or Cognition(), purpose, saved_terms=saved_terms)


def _execute(req: ResearchRequest, paper_reader: Callable | None, cognition: Cognition, purpose: str | None,
             *, saved_terms=()):
    binding = previous = None
    track, recall = req.track, req.recall
    if track is not None or recall is not None:
        from wsc.search import history

        if req.schema_version != 2:
            return {"ok": False, "error": "tracking_requires_v2"}
        if track == "" or recall == "":
            return {"ok": False, "error": "invalid_receipt"}
        try:
            sources = list(req.sources) if req.sources else None
            binding, previous = history.prepare(req.question, req.platform, req.target, sources, track, recall,
                                                needs=req.user_needs, angles=req.angles)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc) if type(exc) is ValueError else "unavailable_receipt"}
        if recall:
            saved = history.recalled(recall, previous, terms=saved_terms, budget=min(req.budget, req.limit))
            return {"ok": True, "query": req.question, "schema_version": 2, "tracking": saved}

    def session():
        scoped = req
        if not req.legacy:
            context = task_view(req)
            question = context.pop("question")
            context["requested_purpose"] = purpose
            draft = yield from cognition.ask("compile_intent", raw_query=question, context=context)
            scoped = replace(req, purpose=purpose or (draft or {}).get("purpose", req.purpose),
                             needs=tuple(dict.fromkeys((*req.user_needs, *(draft or {}).get("needs", ()))))[:8])
        # Even identifier/directory lookups start after the first host step.
        run = _prepare(scoped)
        run.cognition = cognition
        halt = yield from run.steps(_discover, _read_candidate, paper_reader)
        return _deliver(run, halt, binding, previous)

    runner = session()
    return runner if cognition.hosted else cognition.finish(runner)


def _prepare(req: ResearchRequest) -> ResearchRun:
    """Resolve identifiers once, preserving first-round reservations and receipts."""
    q, target, platform, sites = req.search_query or req.question, req.target, req.platform, req.sites
    limit, fetch_budget, timeout = req.limit, req.budget, req.timeout
    track, schema_version = req.track, req.schema_version
    title_query, version = req.title_query, req.version
    proof = None
    if req.paper_title:
        proof = lookup_title(*req.paper_title)
        version = proof.get("version", "")
    if req.find and not req.sources:
        q = version or req.paper_title[0]
    catalogue = {}
    work = locator = ""
    eligible = (not req.find and not req.required_text and platform == "web" and not target and not version and not sites and not req.legacy
                and limit > 0 and fetch_budget and is_module_enabled("search_oss"))
    allow_standard = eligible and schema_version == 2
    standard = standards.requested_section(q) if allow_standard else None
    registry = index = None
    if allow_standard and not standard and min(limit, fetch_budget) >= 2 and (code := standards.status_hint(q)):
        index = _read_candidate(standards.REGISTRY, timeout, (), "", "web", fresh=bool(track), exact=True)
        index["input_url"] = standards.REGISTRY
        if _usable(index) and (entry := standards.resolve_status(index, code)):
            standard, registry = entry
        else:
            registry = {"url": standards.REGISTRY, "error": "unverified_reference"}
    topic = origin_topic(q) if eligible and not standard else ""
    if (eligible and not standard and not topic and (title_query or "《" in q)
            and is_module_enabled("research_catalogue")):
        from wsc.search.catalogue import lookup, work_request

        catalogue = lookup(q, limit)
        if not catalogue or catalogue.get("error") == "title_not_resolved":
            work = work_request(q).get("title", "")
            locator = work_locator(work)
    task = Observation(q, target=target, platform=platform, catalogue=catalogue)
    if not (req.manual or req.terms or req.target or req.find or standard or topic or version
            or work or catalogue.get("records") or catalogue.get("criteria")):
        task.conditions = {term: [] for term in req.needs}
    plan = ResearchPlan(req, task, version=version, origin_topic=topic,
                        standard_url=standard.url if standard else "",
                        locator=locator, work=work, registry=bool(registry),
                        allow_directory=is_module_enabled("search_oss"))
    return ResearchRun(plan, standard=standard, registry=registry, index=index, proof=proof)
