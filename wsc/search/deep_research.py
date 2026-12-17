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
from difflib import SequenceMatcher
from typing import Any

from wsc.fetch.router import fetch
from wsc.kernel.cache import get_search_cache, set_search_cache
from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled
from wsc.search import directory, standards
from wsc.search.aliases import language_titles, work_locator
from wsc.search.criteria import work_request
from wsc.search.bandit import BanditRouter
from wsc.search.catalog import resolve_platform
from wsc.search.fusion import candidate_key, fuse_and_deduplicate, preserve_title, rerank
from wsc.search.observation import Observation, arxiv_version, verify_version
from wsc.search.provenance import declarations
from wsc.search.qualifications import limitation_query
from wsc.search.providers import (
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
    raw = f"{version}|{q}|{plat}|{int(limit)}|{','.join(engines)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _in_scope(url: str, sites: tuple[str, ...]) -> bool:
    if not sites:
        return True
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme in {"http", "https"} and matches_site(parsed.hostname or "", sites)
    except ValueError:
        return False


def federated_search(
    query: str,
    *,
    platform: str = "web",
    limit: int = 10,
    engines: tuple[str, ...] = _BASE_ENGINES + ("directory",),
    cache_ttl: float = 120.0,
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
    ckey = _cache_key(q, canon, limit, engines)
    use_disk_cache = cache_ttl > 0 and not os.environ.get("PYTEST_CURRENT_TEST")
    if use_disk_cache and (cached := get_search_cache(ckey, max_age=cache_ttl)):
        return {**cached, "cached": True}

    sites = target_sites(q)
    if canon != "web":
        dom = str(meta.get("domain") or "")
        # Native social providers can have alternate domains. A generic
        # fallback, however, must honor the domain it was asked to search.
        def scoped(rows: list[dict[str, Any]], domain: str) -> list[dict[str, Any]]:
            return [r for r in rows if _in_scope(r.get("url", ""), sites)
                    and (not domain or _in_scope(r.get("url", ""), (domain,)))]

        raw = scoped(search_platform_cli(canon, q, limit), dom if canon == "github" else "")
        if not raw:
            site_q = f"site:{dom} {q}" if dom else q
            raw = scoped(search_ddgs(site_q, limit), dom)
        deduped = fuse_and_deduplicate({canon: raw})
        ranked, rr = rerank(q, deduped, top_k=limit)
        if canon == "github":
            # Reserve one read for a name match even when wrappers describe the use case better.
            lead = next((r for r in ranked if r.get("repo_match") and not r.get("is_fork")), None)
            if lead:
                ranked = [lead, *(r for r in ranked if r is not lead)]
        res = {"ok": True, "query": q, "platform": canon, "reranker": rr, "count": len(ranked), "results": ranked}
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
    if "ddgs" in engines:
        task_map["ddgs"] = lambda: search_ddgs(q, limit)
    if "mcporter" in engines:
        task_map["mcporter:open-websearch"] = lambda: search_mcporter(q, limit, "open-websearch.search", cancel_event=cancel_ev)
    if "exa" in engines:
        task_map["mcporter:exa"] = lambda: search_mcporter(q, limit, "exa.web_search_exa", cancel_event=cancel_ev)
    if "openserp" in engines:
        # Use one existing OpenSERP route, not a second copy of the same query.
        engine = "baidu" if re.search(r"[\u3400-\u9fff]", q) else "bing"
        task_map["openserp"] = lambda: search_openserp(q, limit, engine=engine, cancel_event=cancel_ev)
    if "tailnet" in engines:
        task_map["tailnet"] = lambda: search_tailnet_searxng(q, limit)
    if "firstparty" in engines:
        if _CODE_INTENT_RE.search(q):
            task_map["firstparty:github"] = lambda: search_github(q, min(limit, 6), cancel_event=cancel_ev, source="firstparty:github")
        if _PAPER_INTENT_RE.search(q):
            task_map["firstparty:arxiv"] = lambda: search_arxiv(q, min(limit, 6), cancel_event=cancel_ev)

    bucket = "zh" if is_cjk_query(q) else "en"
    ordered_names = _BANDIT.rank_arms(list(task_map.keys()), bucket=bucket)

    grouped, deduped, pending_sources, stop = _collect(task_map, ordered_names, sites, bucket, limit, cancel_ev)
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
        "pending_sources": pending_sources,
        "stop_reason": stop,
        "reranker": rr,
        "count": len(ranked),
        "results": ranked,
    }
    if index:
        res["directory_status"] = ("pending" if directory.SOURCE in pending_sources else
                                   "matched" if matches else "no_usable_match")
    if use_disk_cache and ranked:
        set_search_cache(ckey, res, ttl=cache_ttl)
    return res


def _collect(
    task_map: dict[str, Any], ordered_names: list[str], sites: tuple[str, ...],
    bucket: str, limit: int, cancel_ev: threading.Event,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], list[str], str]:
    """Collect in arrival order, sharing one deadline across all sources."""
    # A slow supplier must not hold the client open after cancellation.
    done_q: queue.Queue[tuple[str, list[dict[str, Any]], float]] = queue.Queue()

    def _worker(name: str, fn: Any) -> None:
        t0 = time.perf_counter()
        rows: list[dict[str, Any]] = []
        try:
            rows = fn() or []
            if sites:
                # Apply before early completion: off-site hits must not crowd
                # out the requested source, including on first-party routes.
                rows = [r for r in rows if _in_scope(r.get("url", ""), sites)]
        except Exception:
            rows = []
        done_q.put((name, rows, time.perf_counter() - t0))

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
            name, rows, elapsed = done_q.get(timeout=wait)
        except queue.Empty:
            stop = "overlap_cutoff" if grace else "timeout"
            break
        completed_arms.add(name)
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
    if bucket and stop == "timeout" and not os.environ.get("PYTEST_CURRENT_TEST"):
        for arm in pending_sources:
            _BANDIT.record(arm, bucket=bucket, rows=[], elapsed_sec=14.0)
    return grouped, fused if fused is not None else fuse_and_deduplicate(grouped), pending_sources, stop


def _usable(page: dict[str, Any]) -> bool:
    return (not page.get("error") and 200 <= int(page.get("status") or 0) < 300
            and bool((page.get("markdown") or "").strip())
            and (page.get("meta") or {}).get("text_quality") not in {"low", "incomplete"})


def _read_version(version: str, timeout: float, *, fresh: bool = False) -> dict[str, Any]:
    url = f"https://arxiv.org/abs/{version}"
    page = fetch(url, engine="http", respect_robots=True, timeout=timeout, use_cache=not fresh).to_dict()
    if not _usable(page):
        page["error"] = page.get("error") or "unreadable_version"
    elif not verify_version(page, version, url):
        page["error"] = "unverified_version"
    return page


def _document_query(query: str) -> str:
    """Locate a named document first when its detailed question produced no hits."""
    parts = query.split()
    keep = []
    identifiers = 0
    for part in parts:
        if re.fullmatch(r"site:[\w.-]+", part, re.I):
            keep.append(part)
        elif re.fullmatch(r"[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)+", part):
            identifiers += 1
            keep.append(part)
        elif not part.isalpha() or part.isupper():
            # Never drop operators, literal phrases, exclusions or versions.
            return query
    return " ".join(keep) if identifiers == 1 and len(keep) < len(parts) else query


def _derive_followup_query(query: str, fetched_pages: list[dict[str, Any]]) -> str:
    """Refine with a short title fragment from a readable source."""
    for pg in fetched_pages:
        if not _usable(pg):
            continue
        title = re.sub(re.escape(query), " ", pg.get("title") or "", flags=re.I)
        words = re.findall(r"[^\W_]{2,}", title[:256])
        extra = []
        for term in words:
            if is_cjk_query(term) and len(term) > 8:
                # Prefer a phrase that also occurs in the body to a title cut
                # at an arbitrary character or an entire unsegmented headline.
                match = SequenceMatcher(None, term, pg["markdown"][:6000], autojunk=False).find_longest_match()
                if not 2 <= match.size <= 12:
                    continue
                term = term[match.a:match.a + match.size]
            if len(term) > 32 or term.casefold() in query.casefold() or term.isnumeric() or term.upper() in {"AND", "OR", "NOT"}:
                continue
            extra.append(term)
            if is_cjk_query(term) or len(extra) >= 5:
                break
        if extra:
            return f"{query} {' '.join(extra)}"
    return query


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


def _linked_projects(hits: list[dict], name: str, references: list[str]) -> list[dict]:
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
             "unresolved_links": references[:3]}]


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
) -> dict[str, Any]:
    """Multi-round iterative deep_loop research (`schema_version=1|2`): search -> concurrent fetch -> follow-up round -> cited dossier."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query", "schema_version": schema_version}

    n_rounds = 1 if int(schema_version) <= 1 else max(1, min(int(rounds), 3))
    fetch_budget = max(0, int(max_fetch)) if max_fetch is not None else 4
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
    round_logs: list[dict[str, Any]] = []
    all_pages: list[dict[str, Any]] = []
    all_search_hits: list[dict[str, Any]] = []
    cur_query = f"{target} {q}" if target and target.casefold() not in q.casefold() else q
    last_search_err = ""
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
        fetch_budget = min(len(sources) if max_fetch is None else fetch_budget, max(0, limit))

    if track is not None or recall is not None:
        from wsc.search import history

        if int(schema_version) != 2:
            return {"ok": False, "error": "tracking_requires_v2"}
        if track == "" or recall == "":
            return {"ok": False, "error": "invalid_receipt"}
        try:
            binding, previous = history.prepare(q, platform, target, sources, track, recall)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc) if type(exc) is ValueError else "unavailable_receipt"}
        if recall:
            return {"ok": True, "query": q, "schema_version": 2, "tracking": history.recalled(recall, previous)}

    catalogue = {}
    work = locator = ""
    eligible = (platform == "web" and not target and not version and not sites and int(schema_version) == 2
                and limit > 0 and fetch_budget and is_module_enabled("search_oss"))
    standard = standards.requested_section(q) if eligible else None
    registry = None
    if eligible and not standard and min(limit, fetch_budget) >= 2 and (code := standards.status_hint(q)):
        index = _read_candidate(standards.REGISTRY, timeout, (), "", "web", fresh=bool(track), exact=True)
        index["input_url"] = standards.REGISTRY
        all_pages.append(index)
        if _usable(index) and (entry := standards.resolve_status(index, code)):
            standard, registry = entry
        else:
            registry = {"url": standards.REGISTRY, "error": "unverified_reference"}
    if (not standard and fetch_budget and limit > 0 and int(schema_version) > 1 and platform == "web"
            and not target and not sites and not version and (title_query or "《" in q)
            and is_module_enabled("search_oss")):
        from wsc.search.catalogue import lookup

        catalogue = lookup(q, limit)
        if not catalogue or catalogue.get("error") == "title_not_resolved":
            work = work_request(q).get("title", "")
            locator = work_locator(work)
    task = Observation(q, target=target, platform=platform, catalogue=catalogue)
    if task.focus and int(schema_version) > 1 and fetch_budget and not version:
        cur_query = task.focus
    if catalogue.get("phrase"):
        # Only regroup words the user already provided. Never send catalogue
        # text or an identifier learned from the record to a provider.
        cur_query = catalogue["phrase"]

    linked_name = ""
    references: list[str] = []
    missing: list[str] = []
    for ridx in range(1, n_rounds + 1):
        host = missing[0] if ridx == 2 and missing else ""
        pair = bool(host and cur_query == q)
        scope = tuple(missing) if pair else (host,) if host else sites
        refs, heading = task.manual_leads(host) if host and not pair else ({}, None)
        reuse = any(r["query"] == cur_query for r in round_logs)
        if sources is not None:
            sres = {"ok": True, "sources": ["supplied"], "stop_reason": "supplied",
                    "results": [{"url": u, "source": "supplied"} for u in sources]}
        elif standard:
            sres = {"ok": True, "sources": ["rfc_editor"], "stop_reason": "identifier",
                    "results": [{"url": standard.url, "source": "rfc_editor", "kind": "locator"}]}
        elif version:
            # An identifier is a locator until its landing is verified.
            paper = {"url": f"https://arxiv.org/abs/{version}", "source": "arxiv", "kind": "locator"}
            sres = {"ok": True, "sources": ["arxiv"], "results": [paper], "stop_reason": "identifier"}
        elif ridx == 2 and locator and candidate_key(locator) not in task.seen:
            # One fixed lookup inside the existing second round. No page can
            # nominate a URL, no translation is sent to a provider.
            reuse = False
            sres = {"ok": True, "sources": ["wikipedia"], "stop_reason": "work_locator",
                    "results": [{"url": locator, "source": "wikipedia", "kind": "locator"}]}
        elif pair:
            # Two fixed catalogs share the ordinary search deadline. Give
            # each a slot even when the other returns many similar entries.
            cancel = threading.Event()
            jobs = {h: (lambda h=h, other=other: directory.companion_document(h, other, q, cancel))
                    for h, other in (missing, missing[::-1])}
            groups, _, pending, _ = _collect(jobs, missing, scope, "", limit, cancel)
            docs = [hit for h in missing for hit in groups.get(h, ())]
            sres = {"ok": True, "results": docs, "sources": list(groups), "pending_sources": pending,
                    "directory_status": "matched" if docs else "no_usable_match",
                    "stop_reason": "paired_indexes"}
            reuse = False
        elif refs or heading:
            # Substitute a single publisher index for the whole follow-up.
            # No page-provided terms, URLs or fragments go to a search service.
            try:
                docs = directory.cited_documents(host, refs, limit, heading)
                sres = {"ok": True, "results": docs, "sources": [directory.SOURCE],
                        "directory_status": "matched" if docs else "no_usable_match",
                        "stop_reason": "reference_index"}
            except Exception:
                sres = {"ok": False, "error": "directory_unavailable", "stop_reason": "reference_index"}
        elif reuse:
            # Exhaust untried sources within this round's budget, without
            # repeating a search or counting the same hits a second time.
            sres = {"ok": True, "stop_reason": "reused"}
        else:
            # Only the initial general search can use the title directory.
            # A cited-document lookup above replaces a whole search round.
            opts = {}
            if track:
                opts["cache_ttl"] = 0
            if ridx > 1 or not fetch_budget or target or int(schema_version) <= 1 or cur_query != q:
                opts["engines"] = _BASE_ENGINES
            sres = federated_search(cur_query, platform=platform, limit=limit, **opts)
        s_ok = bool(sres.get("ok"))
        s_err = str(sres.get("error") or "")
        if not s_ok and s_err:
            last_search_err = s_err
        hits = list(sres.get("results") or []) if s_ok else []
        if linked_name and not reuse:
            hits = _linked_projects(hits, linked_name, references)
        if task.aliases and cur_query == f'"{task.aliases[0]["title"]}"':
            # A provider can ignore phrase matching. Keep the original pool
            # available rather than spending a read on an unrelated page.
            alias = task.aliases[0]["title"].casefold()
            hits = [h for h in hits if alias in
                    f"{h.get('title', '')} {h.get('snippet', '')} {urllib.parse.unquote(h.get('url') or '')}".casefold()]
        all_search_hits.extend(hits)
        fresh = []
        for rank, hit in enumerate(hits, 1):
            url = str(hit.get("url") or "")
            if url and _in_scope(url, scope) and (not host or any(directory.manual(url, h) for h in scope)):
                if hit.get("also_seen_at"):
                    hit = {**hit, "also_seen_at": [u for u in hit["also_seen_at"]
                                                   if isinstance(u, str) and _in_scope(u, scope)
                                                   and (not host or directory.manual(u, host))]}
                task.offer(hit, cur_query, rank, ridx)
                if host and sres.get("stop_reason") == "reference_index":
                    task.discovery[url].update({k: hit[k] for k in ("reference", "shared_heading") if k in hit})
                fresh.append(url)
        cap = fetch_budget if ridx == 1 else min(fetch_budget, max(1, fetch_budget // 2))
        if ridx == 1 and registry:
            cap -= 1
        if ridx == 2 and catalogue.get("records"):
            # Reuse only unspent first-round reads within both original ceilings.
            cap = min(fetch_budget, cap + fetch_budget - len(all_pages))
        if target and ridx > 1 and not task.matches:
            # Do not spend the remaining budget reading unrelated namesakes.
            cap = min(cap, 1)
        hit_count = len(task.remaining()) if reuse else len(hits)
        if reuse and (not cap or not hit_count):
            break
        fetched: list[dict[str, Any]] = []
        if sources is not None or pair:
            batches = [task.plan(fresh, cap)]
        else:
            batches = task.batches(fresh, cap) if int(schema_version) > 1 else [list(dict.fromkeys(fresh))[:cap]]
        deadline = time.monotonic() + timeout
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            for to_fetch in batches:
                if not to_fetch:
                    break
                allowance = timeout if not fetched else max(0.0, deadline - time.monotonic())
                def read_scope(url):
                    return next(((h,) for h in scope if directory.manual(url, h)), sites) if host else sites

                pages = ex.map(lambda url: _read_candidate(url, allowance, read_scope(url),
                                                           version, platform, title_query,
                                                           provenance=int(schema_version) > 1,
                                                           work=work if url == locator else "",
                                                           fresh=bool(track), exact=bool(standard or host and url in fresh)), to_fetch)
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
                            task.observe(page, version)
                    fetched.append(page)
                # Do not start another wave after exhausting the original
                # timeout. The unchosen sources remain visible as unread.
                if deadline - time.monotonic() < 1:
                    break
        all_pages.extend(fetched)
        if sres.get("stop_reason") == "work_locator" and not task.aliases:
            s_ok = False
            last_search_err = s_err = next((p.get("error") or "unreadable_work" for p in fetched
                                            if p["input_url"] == locator),
                                           "work_locator_unread")
        if version and not task.originals:
            s_ok = False
            last_search_err = s_err = (fetched[0].get("error") or "unreadable_version") if fetched else "no_fetch_budget"
        round_logs.append({
            "round": ridx,
            "query": cur_query,
            "ok": s_ok,
            "error": s_err,
            "sources": sres.get("sources") or [],
            **({"directory_status": sres["directory_status"]} if "directory_status" in sres else {}),
            "hits": hit_count,
            "reused": reuse,
            "pending_sources": sres.get("pending_sources", []),
            "stop_reason": sres.get("stop_reason", ""),
            "fetched": len(fetched) + int(ridx == 1 and bool(registry)),
        })
        if standard or version or (target and (not fetch_budget or task.matches)):
            break
        if ridx < n_rounds:
            if target:
                # Never remove filters or send terms from an untrusted page
                # as operators. Narrow only a plain question to the supplied name.
                if ridx == 1 and re.fullmatch(r"[\w][\w. ]*", q):
                    cur_query = f"{target.rsplit('/', 1)[-1]} in:name" if platform == "github" else f'"{target}"'
            elif platform == "github" and (linked_name or (hits and hits[0].get("repository_hint"))):
                # Only use the user's term. Do not strip version numbers or
                # qualifiers to look up a bare name. A page cannot add a URL.
                name = linked_name or hits[0]["repository_hint"]
                linked_name = ""
                cur_query = q
                if (ridx == 1 and fetch_budget and name in q.split()
                        and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{2,99}", name)
                        and all(t == name or t.isalpha() for t in q.split())):
                    # Compare individual GitHub routes. A different owner may
                    # be the missing upstream even if a namesake was read.
                    known = {u.rstrip("/").casefold() for u in (*task.discovery, *task.seen)
                             if repository_matches(u, name)}
                    # A navigation link can look like owner/repo. Require a
                    # contextual reference before spending another search.
                    references = list(dict.fromkeys(
                        u for _, u in task.context if repository_matches(u, name)
                        and u.rstrip("/").casefold() not in known))
                    if references:
                        linked_name = name
                        cur_query = f"{name} in:name"
            elif (work or catalogue.get("criteria") or catalogue.get("phrase") or catalogue.get("more")
                  or len(catalogue.get("records", ())) > 1):
                # An unrelated title can turn an artwork into a book or a
                # product. Fall back to the user's exact words instead.
                cur_query = q
            elif ridx == 1 and task.aliases:
                cur_query = f'"{task.aliases[0]["title"]}"'
            elif (ridx == 1 and task.publishers and fetch_budget and limit > 0 and s_ok
                  and is_module_enabled("search_oss") and (missing := task.missing_manuals())):
                task.probe = cur_query = (q if directory.paired_indexes(missing) and limit >= 2 and fetch_budget >= 4
                                          else f"site:{missing[0]} {q}")
            elif task.focus:
                cur_query = task.focus if task.originals else q
            elif ridx == 1 and not hits and s_ok and fetch_budget and limit > 0 and platform == "web":
                cur_query = _document_query(q)
            elif (ridx == 1 and platform == "web" and fetch_budget and limit > 0
                  and (probe := limitation_query(q, task.statements, task.subjects))):
                task.probe = cur_query = probe
            elif task.subjects:
                cur_query = q
            else:
                cur_query = _derive_followup_query(q, fetched)

    any_round_ok = any(r["ok"] for r in round_logs)
    evidence = task.summary(version, fetch_budget, round_logs) if int(schema_version) > 1 else {}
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
    tracking = {}
    if track:
        try:
            tracking = history.record(binding, previous, task.originals, evidence)
        except (ValueError, OSError):
            tracking = {"error": "receipt_write_failed"}
    for page in all_pages:
        body = page.get("markdown") or ""
        page["markdown"] = body[:6000] if body[:6000].strip() else body.lstrip()[:6000]

    if int(schema_version) <= 1:
        out_v1: dict[str, Any] = {
            "ok": any_round_ok,
            "schema_version": 1,
            "query": q,
            "search": {"count": len(all_search_hits), "results": all_search_hits[:limit]},
            "fetched": all_pages,
        }
        if not any_round_ok:
            out_v1["error"] = last_search_err or "all search rounds failed"
        return out_v1

    failed_fetches = [
        {"url": p.get("url"), "input_url": p["input_url"], "engine": p.get("engine"),
         "status": p.get("status"),
         "error": p.get("error") or (p.get("meta") or {}).get("text_quality") or "empty_content"}
        for p in all_pages if not _usable(p)
    ]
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
        "query": q,
        "rounds": round_logs,
        "evidence": evidence,
        "citations": citations,
        "failed_fetches": failed_fetches,
        "fetched": all_pages,
        "search_hits": all_search_hits[: limit * 2],
    }
    if standard and not citations:
        out_v2.update(ok=False, error="section_unverified")
    elif sources is not None and not citations:
        out_v2.update(ok=False, error="no_readable_sources")
    elif task.unmatched and not citations:
        out_v2.update(ok=False, error="topic_unverified")
    elif not out_v2["ok"]:
        out_v2["error"] = last_search_err or "all search rounds failed"
    elif locator and not citations:
        out_v2.update(ok=False, error="no_readable_sources")
    elif target and not task.matches:
        out_v2.update(ok=False, error="target_not_found")
    if track:
        out_v2["tracking"] = tracking
        if tracking.get("error"):
            out_v2["ok"] = False
            out_v2.setdefault("error", tracking["error"])
    return out_v2
