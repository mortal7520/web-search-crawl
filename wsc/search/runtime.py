"""Execute the research plan using the caller's discovery and reading adapters."""
from __future__ import annotations

import concurrent.futures
import math
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable

from wsc.search import directory, standards
from wsc.kernel.net_guard import scrub_credentials
from wsc.search.cognition import Cognition
from wsc.search.delivery import assess
from wsc.search.evidence import ResearchResult, task_view
from wsc.search.fusion import candidate_key
from wsc.search.observation import _usable, mentions_subject
from wsc.search.papers import first_versions, same_title
from wsc.search.planning import Decision, ResearchPlan
from wsc.search.providers import matches_site, repository_matches


def _read_passage(plan: ResearchPlan, proof, reader, fetched: list[dict]) -> dict:
    """Use a verified abstract or the single public PDF explicitly supplied by the user."""
    req, task, version = plan.request, plan.task, plan.version
    if proof:
        abstract = next(iter(task.originals.values()))
        if not same_title((abstract.get("title") or "").removeprefix(f"[{version}]"), req.paper_title[0]):
            task.matches.clear()
            return {"ok": False, "error": "paper_title_mismatch"}
    source = req.sources[0] if req.sources else None
    if source:
        pdf = reader("", req.find, req.column, source=source.partition("#")[0],
                     page=req.pdf_page, timeout=req.timeout)
    else:
        pdf = reader(version, req.find, req.column)
    if not pdf.get("url") or pdf.get("error") == "paper_module_disabled":
        return pdf
    url = pdf["url"]
    read = dict(url=url, input_url=source or url, status=pdf["status"], engine="http", pdf_text=True,
                title=version, markdown=pdf.get("excerpt", ""))
    fetched.append(read)
    task.seen.add(candidate_key(url))
    if pdf["ok"]:
        task.register_landing(read)
        if not source:
            task.discovery[url] = {"sources": ["arxiv_pdf"]}
    else:
        read["error"] = pdf["error"]
    return pdf


@dataclass
class ResearchRun:
    """Execution receipts for one plan. The observation owns all reads and rounds."""
    plan: ResearchPlan
    standard: standards.Standard | None = None
    registry: dict | None = None
    index: dict | None = None
    proof: dict | None = None
    pdf: dict | None = None
    hits: list[dict] = field(default_factory=list)
    error: str = ""
    cognition: Cognition = field(default_factory=Cognition)
    result: ResearchResult | None = None

    def execute(self, discover: Callable, read: Callable, paper_reader: Callable | None = None) -> str:
        """Drive the same steps to completion without a host."""
        return self.cognition.finish(self.steps(discover, read, paper_reader))

    def steps(self, discover: Callable, read: Callable, paper_reader: Callable | None = None):
        """Advance one observed round at a time. Only the planner can stop the run."""
        req, task = self.plan.request, self.plan.task
        while True:
            step = self.plan.decide()
            if step.stop:
                if not req.legacy:
                    self.result = ResearchResult(req, task, assess(self, step.stop), self.cognition)
                    yield from self.result.evaluate()
                return step.stop
            if step.host or step.action == "conditions":
                self.plan.task.probe = step.query
            if step.action == "paper_directory":
                result = {"ok": False, "error": self.proof["error"], "sources": ["datacite"],
                          "stop_reason": "unresolved_title"}
            else:
                result = discover(self.plan, step, fresh=bool(self.plan.request.track))
            hits, fresh = _offer(self, step, result)
            self.plan.check_topic(step, fresh, result)
            task.frontier.suggestions.clear()
            if step.read_limit and self.plan.allows_suggestions(step):
                menu = task.frontier.menu()
                if len(menu) > 1:
                    proposals = yield from self.cognition.ask(
                        "propose_leads", spec=task_view(req), evidence_summary=self._summary(menu, step))
                    task.frontier.nominate(proposals or [], menu)
            count = len(self.plan.task.remaining()) if step.action == "remaining" else len(hits)
            fetched, selections = _read_batch(self, step, fresh, bool(result.get("_pool")), read)
            _record(self, step, result, hits, count, fetched, selections, paper_reader)
            self.plan.checkpoint()

    def _summary(self, menu, step):
        task = self.plan.task
        hits = {h.get("url"): h for h in self.hits}
        rows = []
        for key, url in menu.items():
            source = hits.get(url, {})
            rows.append(dict(lead_id=key, url=scrub_credentials(url),
                             title=scrub_credentials(str(source.get("title", "")))[:180],
                             snippet=scrub_credentials(str(source.get("snippet", "")))[:300]))
        return dict(leads=rows, reads=len(task.readings), failures=len(task.failures),
                    **({"public_probe": scrub_credentials(step.query)} if step.action in {"perspective", "subject_docs"} else {}),
                    pending_checks=task.rounds[-1].get("pending_checks", []) if task.rounds else [],
                    observations=[scrub_credentials(p["excerpt"])[:320] for p in task.passages[-4:]],
                    allowance=step.read_limit)


def _in_scope(url: str, sites: tuple[str, ...]) -> bool:
    if not sites:
        return True
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme in {"http", "https"} and matches_site(parsed.hostname or "", sites)
    except ValueError:
        return False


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


def _offer(run: ResearchRun, step: Decision, sres: dict) -> tuple[list[dict], list[str]]:
    """Register eligible leads with their discovery rank before allocating any reads."""
    plan = run.plan
    req, task = plan.request, plan.task
    ridx, cur_query, cap = len(task.rounds) + 1, step.query, step.read_limit
    scope, host = step.sites, step.host
    s_ok = bool(sres.get("ok"))
    hits = list(sres.get("results") or []) if s_ok else []
    if step.action == "project_index":
        hits = [dict(r, selection_reason="project_name") for r in hits
                if r.get("repo_match") == "name" and not r.get("is_fork")
                and repository_matches(r.get("url") or "", task.frontier.project_probe)]
    if step.subject:
        hits = [h for h in hits if mentions_subject(step.subject, str(h.get("title") or "")[:512])]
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
    strength = {}
    for rank, hit in enumerate(hits, 1):
        url = str(hit.get("url") or "")
        if url and _in_scope(url, scope) and (not host or any(directory.manual(url, h) for h in scope)):
            if hit.get("also_seen_at"):
                hit = {**hit, "also_seen_at": [u for u in hit["also_seen_at"]
                                               if isinstance(u, str) and _in_scope(u, scope)
                                               and (not host or directory.manual(u, host))]}
            task.offer(hit, cur_query, ranks.get(url, rank), ridx)
            if step.subject:
                task.discovery[url]["subject_hint"] = step.subject
                score = hit.get("rrf_score")
                if (type(score) is int or (type(score) is float and math.isfinite(score))) and score > 0:
                    strength[url] = score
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
    if step.subject and len(strength) == len(fresh) > 1:
        # Keep the result ranks intact. A matching root is just a lead,
        # never a reason to infer ownership or skip the landing check.
        # Preserve order on ties. Invalid scores or duplicate URLs skip the bonus.
        best = max(fresh, key=strength.__getitem__)
        root = urllib.parse.urlsplit(best)
        labels = (root.hostname or "").split(".")
        name = step.subject.replace(" ", "").lower()
        if (strength[best] > strength[fresh[0]] and root.scheme == "https"
                and root.netloc.lower() == root.hostname
                and root.path in ("", "/") and not root.query and not root.fragment
                and labels[:-1] in ([name], ["docs", name], ["www", name])
                and labels[-1].isascii() and labels[-1].isalpha()):
            fresh.remove(best)
            fresh.insert(0, best)
            task.discovery[best]["selection_reason"] = "native_subject_root"
    task.reconsider()
    return hits, fresh


def _read_batch(run: ResearchRun, step: Decision, fresh: list[str], pooled: bool, read: Callable):
    """Spend the planner's allowance, observing each wave before selecting the next."""
    plan = run.plan
    req, task = plan.request, plan.task
    track, sites, platform = req.track, req.sites, req.platform
    standard = run.standard
    version, work, locator = plan.version, plan.work, plan.locator
    scope, host = step.sites, step.host
    cap = min(step.read_limit, req.limit) if pooled else step.read_limit
    fetched = []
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

            def read_one(url):
                allowed = next(((h,) for h in scope if directory.manual(url, h)), sites) if host else sites
                if task.named_subject and step.action == "original" and scope:
                    allowed = scope
                if step.action == "project_index" and url in fresh:
                    return read(url, allowance, scope, "", "github", provenance=True, exact=True, fresh=bool(track))
                return read(url, allowance, allowed, url.rsplit("/", 1)[-1] if plan.origin_topic else version,
                            platform, req.title_query, provenance=not req.legacy, work=work if url == locator else "",
                            fresh=bool(track), exact=bool(req.strict_host or standard or host and url in fresh))

            pages = ex.map(read_one, to_fetch)
            for requested, page in zip(to_fetch, pages, strict=True):
                if not req.legacy:
                    page["input_url"] = requested
                    if standard and _usable(page):
                        point = standard.locate(page["markdown"])
                        if "error" in point:
                            page["error"] = point["error"]
                        else:
                            task.observe(page, section=point)
                    elif _usable(page):
                        task.observe(page, version, manual=req.manual)
                    if plan.allows_suggestions(step) and not (work or task.catalogue or task.writer_comparison):
                        task.frontier.feedback(requested, len(task.readings) + len(fetched) + 1,
                                               page.get("status") or 0, _usable(page))
                fetched.append(page)
            task.reconsider()
            # Do not start another wave after exhausting the original
            # timeout. The unchosen sources remain visible as unread.
            if deadline - time.monotonic() < 1:
                break
    return fetched, selections


def _record(run: ResearchRun, step: Decision, sres: dict, hits: list, hit_count: int,
            fetched: list, selections: list, paper_reader: Callable | None) -> None:
    """Include reserved reads and failures in the same round as the originating decision."""
    plan, proof = run.plan, run.proof
    req, task = plan.request, plan.task
    version, locator = plan.version, plan.locator
    ridx = len(task.rounds) + 1
    s_ok = bool(sres.get("ok"))
    s_err = str(sres.get("error") or "")
    if not s_ok and s_err:
        run.error = s_err
    if sres.get("stop_reason") == "work_locator" and not task.aliases:
        s_ok = False
        run.error = s_err = next((p.get("error") or "unreadable_work" for p in fetched
                                        if p["input_url"] == locator),
                                       "work_locator_unread")
    if version and not task.originals:
        s_ok = False
        run.error = s_err = (fetched[0].get("error") or "unreadable_version") if fetched else "no_fetch_budget"
    if req.find:
        run.pdf = pdf = _read_passage(plan, proof, paper_reader, fetched) if s_ok and (task.matches or req.sources) else None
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
        "read_limit": req.budget if ridx == 1 and step.action != "discover" else step.read_limit,
        **({"selections": selections} if selections else {}),
        "query": step.query,
        "ok": s_ok,
        "error": s_err,
        "sources": sres.get("sources") or [],
        **({"directory_status": sres["directory_status"]} if "directory_status" in sres else {}),
        "hits": hit_count,
        **({"candidates": sres["candidates"]} if "candidates" in sres else {}),
        "reused": step.action == "remaining",
        "pending_sources": sres.get("pending_sources", []),
        **({"source_reports": sres["source_reports"], "cached": bool(sres.get("cached"))}
           if "source_reports" in sres else {}),
        "stop_reason": sres.get("stop_reason", ""),
    }, hits, [run.index, *fetched] if ridx == 1 and run.index is not None else fetched)
