"""L3 federated search orchestrator (cooperative cancellation without exit hangs, persistent SQLite cache, BanditRouter) & multi-round `deep_research()` (`schema_version=1|2`)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import queue
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

from wsc.fetch.router import fetch
from wsc.kernel.cache import get_search_cache, set_search_cache
from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled
from wsc.search import directory, standards
from wsc.search.aliases import language_titles, work_locator
from wsc.search.criteria import request_limits, work_request
from wsc.search.bandit import BanditRouter
from wsc.search.catalog import resolve_platform
from wsc.search.fusion import candidate_key, fuse_and_deduplicate, preserve_title, rerank
from wsc.search.observation import Observation, _usable, arxiv_version, verify_version
from wsc.search.papers import first_versions, lookup_title, origin_topic, paper_title, same_title
from wsc.search.provenance import declarations
from wsc.search.planning import Decision, ResearchPlan, ResearchRequest, _document_query
from wsc.search.editions import ManualEntry
from wsc.search.planning import _derive_followup_query as _derive_followup_query  # compatibility
from wsc.search.providers import (
    ProviderRows,
    available_tier0_providers,
    is_cjk_query,
    matches_site,
    repository_matches,
    search_arxiv,
    search_ddgs,
    search_github,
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
    version = "v8" if plat == "github" else "v6"
    if "directory" in engines:
        version = "v10"
    raw = f"{version}|reports1|{q}|{plat}|{int(limit)}|{','.join(engines)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _in_scope(url: str, sites: tuple[str, ...]) -> bool:
    if not sites:
        return True
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme in {"http", "https"} and matches_site(parsed.hostname or "", sites)
    except ValueError:
        return False


def _source_report(rows, accepted):
    rejected = len(rows) - len(accepted)
    state = "usable" if accepted else "off_scope" if rejected else getattr(rows, "state", "unknown")
    return dict(state=state, accepted=len(accepted), off_scope=rejected, filtered=getattr(rows, "filtered", 0))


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
        if not raw:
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
            _retain_candidates(res, {"ddgs" if "ddgs" in reports else canon: raw}, deduped)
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
    if "openserp" in engines:
        # Use one existing OpenSERP route, not a second copy of the same query.
        engine = "baidu" if re.search(r"[\u3400-\u9fff]", q) else "bing"
        task_map["openserp"] = lambda: search_openserp(q, depth, engine=engine, cancel_event=cancel_ev)
    if "tailnet" in engines:
        task_map["tailnet"] = lambda: search_tailnet_searxng(q, limit)
    if "firstparty" in engines:
        if _CODE_INTENT_RE.search(q) and (not sites or matches_site("github.com", sites)):
            task_map["firstparty:github"] = lambda: search_github(q, min(limit, 6), cancel_event=cancel_ev, source="firstparty:github")
        if _PAPER_INTENT_RE.search(q) and (not sites or matches_site("arxiv.org", sites)):
            task_map["firstparty:arxiv"] = lambda: search_arxiv(q, min(limit, 6), cancel_event=cancel_ev)

    for name in skip_sources:
        if name in task_map:
            del task_map[name]
            reports[name] = {"state": "skipped"}
    bucket = "zh" if is_cjk_query(q) else "en"
    ordered_names = _BANDIT.rank_arms(list(task_map.keys()), bucket=bucket)

    grouped, deduped, pending_sources, stop = _collect(task_map, ordered_names, sites, bucket, limit, cancel_ev, reports=reports)
    ranked, rr = rerank(q, deduped, top_k=limit)
    ranked = preserve_title(q, deduped, ranked)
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
    bucket: str, limit: int, cancel_ev: threading.Event, *, reports: dict | None = None,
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
    completed_arms: set[str] = set()
    stop = "complete"
    total_hits = 0
    fused = None
    deadline = time.monotonic() + 14.0
    grace = False
    while len(completed_arms) < len(ordered_names):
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
    return grouped, fused if fused is not None else fuse_and_deduplicate(grouped), pending_sources, stop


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


def _linked_projects(hits: list[dict], name: str, references: tuple[str, ...]) -> list[dict]:
    """Only promote search results. Keep changed-owner hypotheses out of confirmed links."""
    candidates = [h for h in hits if h.get("source") == "gh_cli" and repository_matches(h["url"], name)]
    linked = [{**h, "repo_match": "linked_name", "repository_hint": name}
              for h in candidates if candidate_key(h["url"]) in references]
    if linked:
        return linked
    # A project may have moved. Look for a single candidate whose owner also
    # publishes a related project in this same search. Never infer a redirect.
    family = []
    for hit in candidates:
        if hit.get("is_fork"):
            continue
        prefix = hit["url"].rstrip("/").casefold()
        if any(other.get("source") == "gh_cli" and not other.get("is_fork")
               and other["url"].casefold().startswith(tuple(prefix + sep for sep in "-_."))
               for other in hits):
            family.append(hit)
    if len(family) != 1:
        return []
    return [{**family[0], "repo_match": "same_owner_family", "repository_hint": name,
             "unresolved_links": list(references[:3])}]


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
        topics = ("concurrency", "transaction") if plan.task.writer_comparison else ()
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
                         "original", "manual", "conditions", "title_context"}:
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
        if blocked:
            opts["skip_sources"] = tuple(sorted(blocked))
        if fresh:
            opts["cache_ttl"] = 0
        if (step.action != "discover" or not plan.request.budget or plan.task.target or plan.request.legacy or step.query != q):
            opts["engines"] = _BASE_ENGINES
        return federated_search(step.query, platform=plan.task.platform, limit=limit, **opts)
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
    find: str | None = None,
    column: str = "full",
    paper_reader: Callable | None = None,
) -> dict[str, Any]:
    """Validate one request before any directory, search or document I/O."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "schema_version": schema_version}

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
    if find is not None or column != "full":
        title = paper_title(q)
        if (not (arxiv_version(q) or title) or not find or not find.strip() or len(find) > 256
                or column not in {"left", "right", "full"} or platform != "web" or target
                or schema_version != 2 or limit < 2 or any(x is not None for x in (sources, track, recall))):
            return {"ok": False, "error": "invalid_paper_lookup_scope"}
        if title and (limit < 3 or not is_module_enabled("search_oss")):
            return {"ok": False, "error": "paper_directory_requires_search_and_limit_3"}
        if not is_module_enabled("search_oss") or paper_reader is None:
            return {"ok": False, "error": "paper_reader_unavailable"}
        if fetch_budget < 2 + int(bool(title)):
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
    req = ResearchRequest(question=query.strip(), platform=platform, target=target, sites=tuple(sites),
                          limit=limit, rounds=n_rounds, budget=fetch_budget, timeout=timeout,
                          version=version, sources=tuple(sources or ()), schema_version=int(schema_version),
                          track=track, recall=recall, find=find, column=column, paper_title=title,
                          title_query=title_query, document=document, terms=terms,
                          search_query=search_query, read_ceiling=ceiling, strict_host=bool(host),
                          required_text=required_text, symbol=symbol,
                          manual=ManualEntry.parse(subject) if (int(schema_version) > 1 and not terms and not target
                                  and platform in {"web", "supplied"} and not find and not version) else None)
    return _execute(req, paper_reader)


def _read_passage(plan: ResearchPlan, proof, reader, fetched: list[dict]) -> dict:
    """Only a verified abstract can authorize the reserved document read."""
    req, task, version = plan.request, plan.task, plan.version
    if proof:
        abstract = next(iter(task.originals.values()))
        if not same_title((abstract.get("title") or "").removeprefix(f"[{version}]"), req.paper_title[0]):
            task.matches.clear()
            return {"ok": False, "error": "paper_title_mismatch"}
    pdf = reader(version, req.find, req.column)
    if not pdf.get("url") or pdf.get("error") == "paper_module_disabled":
        return pdf
    url = pdf["url"]
    read = dict(url=url, input_url=url, status=pdf["status"], engine="http",
                title=version, markdown=pdf.get("excerpt", ""))
    fetched.append(read)
    if pdf["ok"]:
        key = candidate_key(url)
        task.originals[key] = read
        task.seen.add(key)
        task.discovery[url] = {"sources": ["arxiv_pdf"]}
    else:
        read["error"] = pdf["error"]
    return pdf


@dataclass
class _Run:
    """Execution receipts for one plan. The observation owns all reads and rounds."""
    plan: ResearchPlan
    standard: standards.Standard | None = None
    registry: dict | None = None
    index: dict | None = None
    proof: dict | None = None
    pdf: dict | None = None
    hits: list[dict] = field(default_factory=list)
    error: str = ""


def _execute(req: ResearchRequest, paper_reader: Callable | None) -> dict:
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
            binding, previous = history.prepare(req.question, req.platform, req.target, sources, track, recall)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc) if type(exc) is ValueError else "unavailable_receipt"}
        if recall:
            return {"ok": True, "query": req.question, "schema_version": 2, "tracking": history.recalled(recall, previous)}

    run = _prepare(req)
    while True:
        step = run.plan.decide()
        if step.stop:
            return _deliver(run, step.stop, binding, previous)
        _run_round(run, step, paper_reader)
        run.plan.checkpoint()


def _prepare(req: ResearchRequest) -> _Run:
    """Resolve identifiers once, preserving first-round reservations and receipts."""
    q, target, platform, sites = req.search_query or req.question, req.target, req.platform, req.sites
    limit, fetch_budget, timeout = req.limit, req.budget, req.timeout
    track, schema_version = req.track, req.schema_version
    title_query, version = req.title_query, req.version
    proof = None
    if req.paper_title:
        proof = lookup_title(*req.paper_title)
        version = proof.get("version", "")
    if req.find:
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
    if eligible and not standard and not topic and (title_query or "《" in q):
        from wsc.search.catalogue import lookup

        catalogue = lookup(q, limit)
        if not catalogue or catalogue.get("error") == "title_not_resolved":
            work = work_request(q).get("title", "")
            locator = work_locator(work)
    task = Observation(q, target=target, platform=platform, catalogue=catalogue)
    plan = ResearchPlan(req, task, version=version, origin_topic=topic,
                        standard_url=standard.url if standard else "",
                        locator=locator, work=work, registry=bool(registry),
                        allow_directory=is_module_enabled("search_oss"))
    return _Run(plan, standard=standard, registry=registry, index=index, proof=proof)


def _run_round(run: _Run, step: Decision, paper_reader: Callable | None) -> None:
    """Execute one decision and record the entire batch before reconsidering."""
    plan = run.plan
    req, task = plan.request, plan.task
    track, limit, sites, platform = req.track, req.limit, req.sites, req.platform
    schema_version, title_query = req.schema_version, req.title_query
    standard, proof = run.standard, run.proof
    version, work, locator = plan.version, plan.work, plan.locator
    ridx, cur_query, cap = len(task.rounds) + 1, step.query, step.read_limit
    scope, host = step.sites, step.host
    reuse = step.action == "remaining"
    if host or step.action == "conditions":
        task.probe = cur_query
    if step.action == "paper_directory":
        sres = {"ok": False, "error": proof["error"], "sources": ["datacite"],
                "stop_reason": "unresolved_title"}
    else:
        sres = _discover(plan, step, fresh=bool(track))
    s_ok = bool(sres.get("ok"))
    s_err = str(sres.get("error") or "")
    if not s_ok and s_err:
        run.error = s_err
    hits = list(sres.get("results") or []) if s_ok else []
    if step.linked_name:
        hits = _linked_projects(hits, step.linked_name, step.references)
    if task.aliases and cur_query == f'"{task.aliases[0]["title"]}"':
        # A provider can ignore phrase matching. Keep the original pool
        # available rather than spending a read on an unrelated page.
        alias = task.aliases[0]["title"].casefold()
        hits = [h for h in hits if alias in
                f"{h.get('title', '')} {h.get('snippet', '')} {urllib.parse.unquote(h.get('url') or '')}".casefold()]
    if req.sites:
        hits = [hit for hit in hits if _in_scope(hit.get("url", ""), req.sites)]
    run.hits.extend(hits)
    ranks = {}
    if plan.origin_topic:
        hits = first_versions(hits)
        ranks = {h["url"]: h["result_rank"] for h in hits}
    if (step.action == "discover" and req.platform == "web" and not req.legacy and not req.target
            and not req.sources and not req.terms and not req.sites and cap > 0):
        reordered = standards.text_edition(task.question, hits)
        if reordered is not hits:
            ranks = {str(hit.get("url")): i for i, hit in enumerate(hits, 1)}
            ranks[reordered[0]["url"]] = ranks[reordered[0]["edition_of"]]
            hits = reordered
    fresh = []
    for rank, hit in enumerate(hits, 1):
        url = str(hit.get("url") or "")
        if url and _in_scope(url, scope) and (not host or any(directory.manual(url, h) for h in scope)):
            if hit.get("also_seen_at"):
                hit = {**hit, "also_seen_at": [u for u in hit["also_seen_at"]
                                               if isinstance(u, str) and _in_scope(u, scope)
                                               and (not host or directory.manual(u, host))]}
            task.offer(hit, cur_query, ranks.get(url, rank), ridx)
            if ranks and (plan.origin_topic or rank == 1):
                task.discovery[url]["edition_of"] = hit["edition_of"]
            if req.terms and not req.sources:
                sample = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"[:2048]
                hints = [term for term in req.terms if term in sample]
                if hints:
                    task.discovery[url]["term_hints"] = hints
            if req.document and not req.sources and plan.document_path(url):
                task.discovery[url]["document_hint"] = True
            if host and sres.get("stop_reason") == "reference_index":
                task.discovery[url].update({k: hit[k] for k in ("reference", "shared_heading") if k in hit})
            fresh.append(url)
    if s_ok and sres.get("_pool") and not plan.origin_topic:
        for entry in sres["_pool"]:
            if _in_scope(entry["url"], scope):
                task.retain(entry, cur_query, ridx, document=plan.document_path(entry["url"]))
    task.reconsider()
    hit_count = len(task.remaining()) if reuse else len(hits)
    fetched = []
    if sres.get("_pool"):
        cap = min(cap, limit)
    deadline = time.monotonic() + req.timeout
    selections = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for to_fetch in plan.batches(step, fresh, cap):
            if not to_fetch:
                break
            if (req.terms or req.manual) and not req.sources:
                selections.append([{"rank": task.discovery[u]["rank"],
                                    "discovered": task.discovery[u]["round"],
                                    "reason": task.discovery[u].get("reason", "ranking"),
                                    "sought": task.discovery[u].get("sought", [])} for u in to_fetch])
            allowance = req.timeout if not fetched else max(0.0, deadline - time.monotonic())
            def read_scope(url):
                return next(((h,) for h in scope if directory.manual(url, h)), sites) if host else sites

            pages = ex.map(lambda url: _read_candidate(url, allowance, read_scope(url),
                                                       url.rsplit("/", 1)[-1] if plan.origin_topic else version,
                                                       platform, title_query,
                                                       provenance=int(schema_version) > 1,
                                                       work=work if url == locator else "",
                                                       fresh=bool(track), exact=bool(req.strict_host or standard or host and url in fresh)), to_fetch)
            for requested, page in zip(to_fetch, pages, strict=True):
                if int(schema_version) > 1:
                    page["input_url"] = requested
                    if standard and _usable(page):
                        point = standard.locate(page["markdown"])
                        if "error" in point:
                            page["error"] = point["error"]
                        else:
                            task.observe(page, section=point)
                    elif _usable(page):
                        task.observe(page, version, manual=req.manual)
                fetched.append(page)
            task.reconsider()
            # Do not start another wave after exhausting the original
            # timeout. The unchosen sources remain visible as unread.
            if deadline - time.monotonic() < 1:
                break
    if sres.get("stop_reason") == "work_locator" and not task.aliases:
        s_ok = False
        run.error = s_err = next((p.get("error") or "unreadable_work" for p in fetched
                                        if p["input_url"] == locator),
                                       "work_locator_unread")
    if version and not task.originals:
        s_ok = False
        run.error = s_err = (fetched[0].get("error") or "unreadable_version") if fetched else "no_fetch_budget"
    if req.find:
        run.pdf = pdf = _read_passage(plan, proof, paper_reader, fetched) if s_ok and task.matches else None
        if proof:
            fetched.insert(0, dict(url=proof["registry"], input_url=proof["registry"], engine="http",
                                   status=proof["status"], markdown="", verified_metadata="error" not in proof,
                                   error=proof.get("error", "")))
        if s_ok and not (pdf and pdf["ok"]):
            s_ok = False
            run.error = s_err = pdf["error"] if pdf else "unverified_version"
    task.finish_round({
        "round": ridx,
        "action": step.action,
        "read_limit": req.budget if ridx == 1 else step.read_limit,
        **({"selections": selections} if selections else {}),
        "query": cur_query,
        "ok": s_ok,
        "error": s_err,
        "sources": sres.get("sources") or [],
        **({"directory_status": sres["directory_status"]} if "directory_status" in sres else {}),
        "hits": hit_count,
        **({"candidates": sres["candidates"]} if "candidates" in sres else {}),
        "reused": reuse,
        "pending_sources": sres.get("pending_sources", []),
        **({"source_reports": sres["source_reports"], "cached": bool(sres.get("cached"))}
           if "source_reports" in sres else {}),
        "stop_reason": sres.get("stop_reason", ""),
    }, hits, [run.index, *fetched] if ridx == 1 and run.index is not None else fetched)


def _deliver(run: _Run, halt: str, binding, previous) -> dict:
    """Assemble both output schemas from the stopped plan without fetching more pages."""
    plan = run.plan
    task, req = plan.task, plan.request
    q, catalogue = task.question, task.catalogue
    version, locator = plan.version, plan.locator
    standard, registry, proof, pdf = run.standard, run.registry, run.proof, run.pdf
    limit, fetch_budget, schema_version = req.limit, req.budget, req.schema_version
    target, track, sources = req.target, req.track, req.sources or None
    any_round_ok = any(r["ok"] for r in task.rounds)
    evidence = task.summary(version, fetch_budget) if int(schema_version) > 1 else {}
    if evidence:
        evidence["halt"] = halt
    if registry:
        evidence["registry"] = registry
        if "error" in registry:
            evidence["gaps"].append("unverified_reference")
    if standard:
        if not task.originals:
            evidence["gaps"].append("section_unverified")
        else:
            evidence["direct"] = [{"url": standard.url, "basis": "rfc_section"}]
            if task.passages[0]["partial"]:
                evidence["gaps"].append("section_partial")
    if sources is not None and len(sources) > 1 and len(task.originals) < 2:
        evidence["gaps"].append("insufficient_comparable_sources")
    if locator and task.aliases:
        evidence["gaps"].append("identity_unverified")
        if catalogue.get("error") == "title_not_resolved":
            from wsc.search.catalogue import lookup

            catalogue = lookup(q, limit, title_leads=task.aliases)
    if catalogue:
        evidence["catalogue"] = catalogue
        if catalogue.get("error"):
            code = catalogue["error"]
            evidence["gaps"].append(code if code in {"title_not_resolved", "no_catalogue_record"}
                                    else "catalogue_unavailable")
        elif catalogue.get("counts"):
            if not catalogue["counts"]["match"]:
                evidence["gaps"].append("no_verified_catalogue_match")
            elif catalogue["counts"]["match"] > 1:
                evidence["gaps"].append("ambiguous_catalogue_records")
            if catalogue["counts"]["unknown"]:
                evidence["gaps"].append("unverified_catalogue_records")
        elif catalogue.get("more") or len(catalogue["records"]) > 1:
            evidence["gaps"].append("ambiguous_catalogue_records")
    if proof:
        evidence["paper_lookup"] = proof
        if "error" in proof or run.error == "paper_title_mismatch":
            evidence["gaps"].append(run.error)
            evidence["stop"] = run.error
    if pdf and pdf.get("error") != "paper_title_mismatch":
        evidence["pdf"] = pdf
        if pdf["ok"]:
            evidence["stop"] = "pdf_passage_found"
        else:
            evidence["gaps"].append("pdf_passage_unverified")
            evidence["stop"] = "pdf_passage_unverified"
        if pdf.get("truncated") or pdf.get("empty_pages"):
            evidence["gaps"].append("pdf_partial")
    if evidence:
        evidence["assessment"] = plan.assess(evidence)
        if req.manual:
            support = evidence["assessment"]["supported_by"]
            evidence["direct"] = [{"url": u, "basis": "manual_entry"} for u in support]
            task.rounds[-1]["progress"] = evidence["assessment"]["status"]
        if req.required_text and (req.symbol or target):
            support = evidence["assessment"]["supported_by"]
            evidence["direct"] = [d for d in evidence["direct"] if d["url"] in support]
            if target and not support and evidence["stop"] == "name_matched":
                evidence["stop"] = "target_terms_missing"
        if req.find or req.terms or plan.origin_topic or "writer_limits" in evidence:
            task.rounds[-1]["progress"] = evidence["assessment"]["status"]
    tracking = {}
    if track:
        from wsc.search import history

        try:
            tracking = history.record(binding, previous, task.originals, evidence)
        except (ValueError, OSError):
            tracking = {"error": "receipt_write_failed"}
    for page in task.readings:
        body = page.get("markdown") or ""
        page["markdown"] = body[:6000] if body[:6000].strip() else body.lstrip()[:6000]

    if int(schema_version) <= 1:
        out_v1: dict[str, Any] = {
            "ok": any_round_ok,
            "schema_version": 1,
            "query": q,
            "search": {"count": len(run.hits), "results": run.hits[:limit]},
            "fetched": task.readings,
        }
        if not any_round_ok:
            out_v1["error"] = run.error or "all search rounds failed"
        return out_v1

    citations = [
        {
            "index": i,
            "url": p.get("url"),
            "input_url": p["input_url"],
            "discovery": task.discovery[p["input_url"]],
            "title": p.get("title"),
            "engine": p.get("engine"),
            "status": p.get("status"),
            "chars": len(p.get("markdown") or ""),
            "archive_ref": p.get("body_sha") or (p.get("meta") or {}).get("archive_ref", ""),
        }
        for i, p in enumerate(task.originals.values(), 1)
    ]
    out_v2: dict[str, Any] = {
        "ok": any_round_ok or bool(catalogue.get("counts", {}).get("match", catalogue.get("records"))),
        "schema_version": 2,
        "query": req.question,
        "rounds": task.rounds,
        "evidence": evidence,
        "citations": citations,
        "failed_fetches": task.failures,
        "fetched": task.readings,
        "search_hits": run.hits[: limit * 2],
    }
    if proof and "error" in proof:
        out_v2["paper_lookup"] = proof  # v2 callers predating round accounting
    if standard and not citations:
        out_v2.update(ok=False, error="section_unverified")
    elif sources is not None and not citations:
        out_v2.update(ok=False, error="no_readable_sources")
    elif task.unmatched and not citations:
        out_v2.update(ok=False, error="topic_unverified")
    elif not out_v2["ok"]:
        out_v2["error"] = run.error or "all search rounds failed"
    elif locator and not citations:
        out_v2.update(ok=False, error="no_readable_sources")
    elif target and not task.matches:
        out_v2.update(ok=False, error="target_not_found")
    elif req.manual and not evidence["assessment"]["supported_by"]:
        out_v2.update(ok=False, error="manual_entry_missing")
    elif plan.origin_topic and not evidence.get("proposals"):
        out_v2.update(ok=False, error="proposal_unverified")
    elif req.required_text and (req.symbol or target) and not evidence["assessment"]["supported_by"]:
        out_v2.update(ok=False, error="signature_missing" if req.symbol else "target_terms_missing")
    if track:
        out_v2["tracking"] = tracking
        if tracking.get("error"):
            out_v2["ok"] = False
            out_v2.setdefault("error", tracking["error"])
    return out_v2
