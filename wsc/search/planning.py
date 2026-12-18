"""Decision boundary for one research request. No I/O or global task state."""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import unquote, urlsplit

from wsc.search import directory
from wsc.search.editions import ManualEntry, later_change
from wsc.search.aliases import locate_title, shared_excerpt, signature_excerpt
from wsc.search.fusion import candidate_key
from wsc.search.observation import Observation, _usable
from wsc.search.papers import proposal
from wsc.search.providers import distinctive_project, is_cjk_query, repository_matches, target_sites, web_project_name
from wsc.search.qualifications import limitation_query
from wsc.search.sections import main_heading, topic_terms


@dataclass(frozen=True)
class Decision:
    action: str
    query: str
    read_limit: int
    sites: tuple[str, ...]
    host: str = ""
    refs: dict | None = None
    heading: dict | None = None
    linked_name: str = ""
    references: tuple[str, ...] = ()
    stop: str = ""
    subject: str = ""


@dataclass(frozen=True)
class TaskSpec:
    """Immutable user scope. Never replace the user's question with a discovered identifier."""
    question: str
    platform: str
    target: str
    sites: tuple[str, ...]
    limit: int
    rounds: int
    budget: int
    timeout: float
    version: str = ""
    sources: tuple[str, ...] = ()
    schema_version: int = 2
    track: str | None = None
    recall: str | None = None
    find: str | None = None
    column: str = "full"
    paper_title: tuple[str, str | None] | None = None
    title_query: str = ""
    document: str = ""
    terms: tuple[str, ...] = ()
    search_query: str = ""
    read_ceiling: int | None = None
    strict_host: bool = False
    required_text: tuple[str, ...] = ()
    symbol: str = ""
    manual: ManualEntry | None = None
    purpose: str = "locate"
    needs: tuple[str, ...] = ()
    user_needs: tuple[str, ...] = ()
    angles: tuple[str, ...] = ()
    pdf_page: int | None = None

    @property
    def legacy(self):
        return self.schema_version <= 1


# Keep the import used by earlier Python integrations.
ResearchRequest = TaskSpec


@dataclass(frozen=True)
class ResearchPlan:
    request: ResearchRequest
    task: Observation
    version: str = ""
    standard_url: str = ""
    locator: str = ""
    work: str = ""
    registry: bool = False
    allow_directory: bool = True
    origin_topic: str = ""

    def document_path(self, url: str) -> bool:
        label = self.request.document.casefold()
        if not label:
            return False
        try:
            path = unquote(urlsplit(url).path).rstrip("/").rsplit("/", 1)[-1]
        except ValueError:
            return False
        return path.casefold() in {label, label + ".html", label + ".htm"}

    def _text_support(self, checks: list[dict]) -> list[str]:
        """Only the same landing can satisfy the identity and all required text checks."""
        req = self.request
        if not req.terms:
            return []
        expected = {("literal", term) for term in req.terms}
        if req.document:
            expected.add(("document_label", None))
        if req.symbol:
            expected.add(("signature", req.symbol))
        if req.target:
            expected.add(("address" if req.platform == "github" else "title", req.target))
        common = None
        for row in checks:
            key = row["kind"], row.get("term")
            if key not in expected or row["state"] != "observed":
                continue
            expected.remove(key)
            urls = set(row["urls"])
            common = urls if common is None else common & urls
        if expected or not common:
            return []
        return [p["url"] for p in self.task.originals.values() if p["url"] in common]

    def _sought_terms(self, checks):
        """If all words were seen separately, seek their conjunction again."""
        return tuple(c["term"] for c in checks
                     if c["kind"] == "literal" and c["state"] != "observed") or self.request.terms

    def allows_suggestions(self, step: Decision) -> bool:
        return self._open_question() and not step.host and step.action != "project_index"

    def _open_question(self) -> bool:
        req = self.request
        return not (req.legacy or req.sources or req.manual or req.target or req.terms
                    or req.required_text or req.symbol or req.version or self.version
                    or self.origin_topic or self.standard_url)

    def _perspective(self) -> str:
        """Only the original public topic, never an observed title or a private checklist."""
        req, t = self.request, self.task
        if (req.platform != "web" or req.purpose == "locate" or req.rounds < 2 or req.legacy
                or req.manual or req.target or req.terms or req.required_text or req.symbol or req.find
                or req.sources or req.version or self.version or self.standard_url
                or self.work or self.origin_topic or t.catalogue or t.writer_comparison):
            return ""
        q = req.search_query or t.question
        if req.sites and req.sites != target_sites(q):
            return ""
        if req.angles:
            return next((f"{q} {a}" for a in req.angles
                         if not any(log["query"] == f"{q} {a}" for log in t.rounds)), "")
        if len(t.rounds) > 1 or t.publishers or t.subjects or t.focus:
            return ""
        if req.purpose == "counterexample" or req.purpose in {"compare", "investigate"} and t.passages:
            return limitation_query(q, t.statements, requested=True)
        return ""

    def _adds_topic(self, known, url):
        """Only compare a visible title with the original question, never a snippet."""
        t = self.task
        title = t.previews.get(url, ("",))[0]
        return known < t.topic.intersection(topic_terms(title))

    def check_topic(self, step: Decision, fresh, result):
        """If all previews missed every cue, test one body before committing the rest."""
        t, req = self.task, self.request
        if (t.rounds or step.action != "discover" or req.platform != "web" or req.sites
                or self.work or t.catalogue or t.publishers or t.subjects or t.focus or t.records
                or not self.allows_suggestions(step)):
            return
        # The English fallback can collapse distinct CJK terms into [UNK].
        # Swap only the first two read choices on a strict title gain AND a
        # stronger native rank. Preserve the displayed list and recorded ranks.
        if (req.purpose == "locate" and not req.user_needs and not t.targets and req.limit >= 2
                and step.read_limit and is_cjk_query(t.question)
                and result.get("reranker") == "flashrank_onnx" and len(fresh) >= 2):
            rows = result.get("results") or []
            if len(rows) >= 2 and fresh[:2] == [r.get("url") for r in rows[:2]]:
                a, b = (r.get("rrf_score") for r in rows[:2])
                known = t.topic.intersection(topic_terms(t.previews.get(fresh[0], ("",))[0]))
                if (isinstance(a, (int, float)) and isinstance(b, (int, float)) and a < b
                        and self._adds_topic(known, fresh[1])):
                    fresh[0], fresh[1] = fresh[1], fresh[0]
                    t.discovery[fresh[0]]["reason"] = "title_coverage"
        name = web_project_name(t.question.split())
        if not name.isalpha():
            return
        # Two unqualified keywords can be a broad search. Inferring an
        # exclusive project from capitalization alone would drop every
        # candidate. Keep the normal two-round locator unless the previews
        # identify the subject or the caller supplied a concrete checklist.
        identified = len(t.topic) > 2 or (
            len(t.topic) == 2 and any(name.casefold() in t.hints.get(u, ()) for u in fresh))
        if req.purpose == "locate" and (req.user_needs or identified):
            t.named_subject = name
            if req.user_needs or t.targets:
                # An explicit checklist asks for text. Weak previews alone
                # are not a reason to switch to the repository index.
                return
        if (req.rounds < 2 or not self.allow_directory or req.read_ceiling == 1 or not step.read_limit
                or len(t.topic) < 2 or len(set(fresh)) < 2 or t.targets
                or any(url not in t.previews or t.hints.get(url) for url in fresh)):
            return
        channels = set(result.get("source_reports") or ()) | set(result.get("pending_sources") or ())
        if (not channels.intersection({"firstparty:github", "github"})
                and not any(name.casefold() in u.casefold() for u in fresh)):
            t.frontier.project_probe = name

    def _named_retry(self, cap: int) -> Decision | None:
        """Use an already indexed lead first. Never query a checklist or follow a menu URL."""
        t, req = self.task, self.request
        if not t.named_subject or t.targets or not cap or req.rounds < 2:
            return None
        matches = [p for term in req.user_needs for p in t.conditions.get(term, ())]
        if any(not p.get("link_only") for p in matches):
            return None
        name = t.named_subject.casefold()
        if t.named_lead(condition=bool(t.originals)):
            return Decision("remaining", t.question, cap, req.sites)
        if not t.originals and t.unmatched:
            return Decision("document", t.named_subject, cap, ())
        # Only a public search hit, corroborated by its landing, can scope
        # another search. No guessed suffix, redirected host or page text.
        for point in matches:
            page = t.originals[candidate_key(point["url"])]
            url = page.get("input_url")
            if url != page["url"] or url != (page.get("meta") or {}).get("final_url"):
                continue
            host = urlsplit(url).hostname or ""
            labels = host.removeprefix("www.").split(".")
            if len(labels) == 2 and labels[0] == name and labels[1].isalpha() and host.isascii():
                return Decision("original", f"site:{host} {t.question}", cap, (host,))
        return None

    def batches(self, step: Decision, fresh: list[str], cap: int):
        """Select reads under one decision. Never reorder or shorten an explicit source list."""
        req, task = self.request, self.task
        # Reads for a hard constraint or a known object take precedence.
        free = self.allows_suggestions(step)
        task.frontier.exploring = req.purpose != "locate" and free
        task.frontier.conditions = (req.needs if task.frontier.exploring else req.user_needs if free else ())
        if req.legacy:
            yield list(dict.fromkeys(fresh))[:cap]
        elif step.action == "project_index" or (task.named_subject and step.action == "original" and step.sites):
            # An exact identity lead can consume only one slot. Keep other
            # search results in the frontier, outside this specialist read.
            if cap and (lead := next((u for u in fresh if candidate_key(u) not in task.seen), None)):
                task.seen.add(candidate_key(lead))
                task.discovery[lead]["reason"] = "project_name" if step.action == "project_index" else "named_candidate"
                yield [lead]
        elif step.action in {"supplied", "paired_indexes"}:
            yield task.plan(fresh, cap)
        elif req.manual:
            for attempted in range(cap):
                candidates = task.remaining()
                if not candidates:
                    break
                chosen = max(candidates, key=req.manual.priority)
                yield task.plan([chosen], 1, manual_hint=chosen)
                if entry := next((p for p in task.manual_entries if p["pinned"]), None):
                    if attempted + 1 < cap and not later_change(task.manual_entries):
                        other = next((u for u in task.remaining() if req.manual.companion(entry["url"], u)), None)
                        if other:
                            yield task.plan([other], 1, manual_hint=other)
                    break
        elif not task.rounds and task.frontier.project_probe and cap:
            yield task.plan(fresh, 1)
            if task.originals and cap > 1:
                yield from task.batches(fresh, cap - 1)
        elif not task.rounds and task.named_subject and not task.targets and cap > 1:
            yield task.plan(fresh, 1)
            # The next decision rechecks the actual remaining budget.
            retry = self._named_retry(cap - 1)
            if not retry or retry.action == "remaining":
                if cap == 2:
                    yield task.plan(fresh, 1, reserved=True)
                else:
                    yield from task.batches(fresh, cap - 1)
        elif not req.terms:
            yield from task.batches(fresh, cap, perspective=step.action in {"perspective", "subject_docs"})
        else:
            # Read one leading candidate before committing the rest of the budget.
            # Recheck between waves; failed pages consume slots just like successful ones.
            checks = task.checks
            width = 1
            while cap > 0:
                group = task.plan(fresh, min(width, cap), missing=self._sought_terms(checks))
                if not group:
                    break
                yield group
                cap -= len(group)
                if not cap or not task.remaining():
                    break
                checks = self._checks()
                if self._text_support(checks):
                    break
                width = min(width * 2, 4)

    def checkpoint(self) -> None:
        """Publish the same checks to planning and delivery before previews are truncated."""
        if self.request.legacy:
            return
        task = self.task
        task.checks = self._checks()
        log = task.rounds[-1]
        recovered = sum(1 for row in task.discovery.values() if row.get("recovered_round") == len(task.rounds))
        if recovered or "candidates" in log:
            log["candidates"] = {**log.get("candidates", {}), "recovered": recovered}
        task.rounds[-1]["pending_checks"] = [
            c.get("term", c["kind"]) for c in task.checks if c["state"] != "observed"
        ]
        if self.request.terms:
            log["supported_by"] = self._text_support(task.checks)
            if not log["supported_by"] and not log["pending_checks"]:
                log["pending_checks"].append("common_source")

    def _checks(self) -> list[dict]:
        """Record exactly what was observed. A satisfied check does not verify the entire answer."""
        req, task = self.request, self.task
        checks = []

        def check(kind, urls, *, candidate=False, **detail):
            state = ("candidate" if candidate else "observed") if urls else "missing"
            checks.append(dict(kind=kind, state=state, urls=list(urls), **detail))

        if req.sources:
            for source in req.sources:
                route = task.landings.get(candidate_key(source))
                check("source", [route["url"]] if route and route["input_url"] == source else [],
                      input_url=source)
        if req.target and not req.required_text:
            check("target", task.matches, candidate=req.platform != "github" or "/" not in req.target)
        if task.writer_comparison and task.rounds and task.rounds[0].get("action") == "paired_indexes":
            from wsc.search.connectors.writers import writer_limits
            points = writer_limits(task.manuals().values())
            check("writer_limits", [p["url"] for p in points], points=points)
        elif self.origin_topic:
            points = [p for page in task.originals.values() if (p := proposal(page, self.origin_topic))]
            points.sort(key=lambda p: p["submitted"])
            check("proposal", [p["url"] for p in points], points=points)
        elif req.manual:
            entries = task.manual_entries
            check("manual_entry", [p["url"] for p in entries if p["pinned"]], points=entries)
        elif self.standard_url:
            check("section", [p["url"] for p in task.passages if not p.get("partial")])
        elif self.version or req.find:
            if self.version:
                check("version", task.matches)
            if req.find:
                check("pdf_passage", [p["url"] for p in task.originals.values() if p.get("pdf_text")])
        elif req.terms:
            self._text_checks(check)
        elif not req.target:
            check("passage", [p["url"] for p in task.passages])
        return checks

    def _text_checks(self, check):
        req, task = self.request, self.task
        pages = task.originals.values()
        if req.target:
            pages = [p for p in pages if p["url"] in task.matches]
            # Only the name or address is checked here. Authenticity is separate.
            check("address" if req.platform == "github" else "title", task.matches, term=req.target)
        if req.document:
            # Require the landed address AND a title label. A mention, a provider
            # snippet, or a link to another document does not establish identity.
            label = req.document
            pages, conflicts = [], []
            pattern = re.compile(rf"{re.escape(label)}(?:$|[\s:：|])", re.I)
            for page in task.originals.values():
                url = page["url"]
                if not self.document_path(url) or not pattern.match((page.get("title") or "").strip()):
                    continue
                heading = main_heading(page["markdown"])
                relations = sorted({claim["version_relation"] for (origin, _), claim in task.origins.items()
                                    if origin == url and claim.get("version_relation")})
                if heading and not pattern.match(heading["title"]):
                    conflicts.append(dict(url=url, reason="heading_mismatch", heading=heading))
                elif relations:
                    conflicts.append(dict(url=url, reason="other_version", relations=relations))
                else:
                    pages.append(page)
            check("document_label", [p["url"] for p in pages] or [c["url"] for c in conflicts],
                  label=label, candidate=not pages, conflicts=conflicts)
        # Keep one witness per term even if no single landing satisfies the request.
        # The URL intersection in _text_support still decides joint support.
        best, provisional = [], []
        witnesses = {}
        for page in pages:
            if req.symbol:
                if point := signature_excerpt(page["markdown"], req.symbol, req.terms):
                    best = [dict(term=term, url=page["url"], **point) for term in req.terms]
                    check("signature", [page["url"]], term=req.symbol)
                    break
                if not provisional and (point := shared_excerpt(page["markdown"], req.terms, task.question)):
                    provisional = [dict(term=term, url=page["url"], **point) for term in req.terms]
                continue
            if req.required_text and not req.document and len(req.terms) > 1:
                if point := shared_excerpt(page["markdown"], req.terms, task.question):
                    best = [dict(term=term, url=page["url"], **point) for term in req.terms]
                    break
            found = [(term, locate_title(page["markdown"], term, exact=term in req.required_text))
                     for term in req.terms]
            points = [dict(term=term, url=page["url"], **point) for term, point in found if point]
            for point in points:
                witnesses.setdefault(point["term"], point)
            if len(points) > len(best):
                best = points
                if not req.required_text and len(best) == len(req.terms):
                    break
        if req.symbol and not best:
            check("signature", [], term=req.symbol)
        witnesses.update((point["term"], point) for point in best or provisional)
        for term in req.terms:
            points = [witnesses[term]] if term in witnesses else []
            check("literal", [p["url"] for p in points], candidate=not best, term=term, points=points)

    def assess(self, evidence: dict) -> dict:
        """What did the run establish? Neither transport success nor a halt proves a match."""
        task = self.task
        gaps = evidence["gaps"]
        if task.failures:
            gaps.append("read_failures")
        if any("source_reports" in log and not log["hits"] for log in task.rounds) and not task.discovery:
            gaps.append("no_candidates")
        if self.request.sources and task.remaining():
            gaps.append("source_pool_partial")
        checks = task.checks
        text_support = self._text_support(checks)
        status = task.progress()
        observed = {c["kind"] for c in checks if c["state"] == "observed"}
        if "writer_limits" in evidence:
            status = "bounds_located" if len(evidence["writer_limits"]) == 2 else "unresolved"
            if status == "unresolved":
                gaps.append("bounds_missing")
        elif self.origin_topic:
            evidence["proposals"] = next((c["points"] for c in checks if c["kind"] == "proposal"), [])
            gaps.append("priority_unverified" if evidence["proposals"] else "proposal_unverified")
            status = "proposal_located" if evidence["proposals"] else "unresolved"
        elif self.request.manual:
            status = "entry_located" if "manual_entry" in observed else "unresolved"
            if change := later_change(task.manual_entries):
                evidence["later_change"] = change
            if status == "unresolved":
                gaps.append("manual_entry_missing")
        elif self.request.find:
            status = "passage_located" if "pdf_passage" in observed else "unresolved"
        elif self.standard_url or self.version or (task.target and not self.request.terms):
            if not evidence["direct"]:
                status = "unresolved"
            elif "section" in observed:
                status = "section_located"
            elif "version" in observed:
                status = "version_located"
            elif "target" in observed:
                status = "address_located"
            else:
                status = "candidate"
        elif self.request.terms:
            if self.request.document and "document_label" not in observed:
                disputed = any(c["kind"] == "document_label" and c["state"] == "candidate" for c in checks)
                gaps.append("document_identity_uncertain" if disputed else "document_label_missing")
                status = "candidate" if disputed else "unresolved"
            elif not text_support:
                status = "candidate" if task.originals else "unresolved"
                gaps.append("signature_missing" if self.request.symbol else "target_terms_missing" if task.target
                            else "document_terms_missing")
            else:
                status = "document_terms_located" if self.request.document else "text_located"
        elif evidence.get("catalogue", {}).get("records"):
            status = "candidate"
        elif status == "unresolved" and task.originals:
            gaps.append("no_matching_passage")
        req = self.request
        required = ("writer_limits" if "writer_limits" in evidence else
                    "proposal" if self.origin_topic else "manual_entry" if req.manual else "pdf_passage" if req.find else "section" if self.standard_url else
                    "version" if self.version else "signature" if req.symbol else
                    "target_text" if req.target and req.terms else "target" if req.target else
                    "document_terms" if req.document else
                    "body_text" if req.required_text else
                    "supplied_sources" if req.sources else "relevant_passages")
        # Reference only the check that establishes this particular status.
        # An accessible source or a matching name is not proof of the requested passage.
        basis = {"bounds_located": "writer_limits", "proposal_located": "proposal", "entry_located": "manual_entry", "passages": "passage", "version_located": "version", "section_located": "section",
                 "passage_located": "pdf_passage", "address_located": "target"}.get(status)
        support = dict.fromkeys(u for c in checks if c["kind"] == basis and c["state"] == "observed"
                                for u in c["urls"])
        context = ""
        if required in {"body_text", "target_text", "target", "relevant_passages", "supplied_sources"}:
            context = re.sub(r"(?i)(?:^|\s)site:[\w.-]+(?=\s|$)", "", task.question).strip()
            if context == req.target:
                context = ""
        return {"status": status, "checks": checks, "required": required,
                "supported_by": text_support if req.terms else list(support),
                **({"query_context": context} if context else {}),
                **({"total_read_limit": req.read_ceiling} if req.read_ceiling is not None else {}),
                "platform": req.platform, "target": req.target or req.symbol,
                "reads": len(task.readings), "failed_reads": len(task.failures),
                "sites": list(self.request.sites), "source_count": len(self.request.sources),
                "version": req.manual.series if req.manual else self.version, "round_limit": self.request.rounds,
                "first_read_limit": self.request.budget, "timeout_per_round": self.request.timeout}

    def decide(self) -> Decision:
        """Read the previous outcome, then issue exactly one action or a terminal reason."""
        task = self.task
        q, target, platform = task.question, task.target, task.platform
        logs, hits = task.rounds, task.last_hits
        count = len(logs)

        def halt(reason):
            return Decision("stop", q, 0, self.request.sites, stop=reason)

        if self.request.paper_title and not self.version:
            if count:
                return halt("unresolved_title")
            return Decision("paper_directory", self.request.paper_title[0], 0, ())
        if count == 0:
            if (task.writer_comparison and self.allow_directory and self.request.budget >= 2
                    and self.request.limit >= 2 and not self.request.sites and not self.request.terms
                    and not self.request.legacy):
                hosts = tuple(task.publishers.values())
                return Decision("paired_indexes", q, 2, hosts, hosts[0])
            if self.origin_topic:
                return Decision("paper_origin", f'site:arxiv.org "we propose" "{self.origin_topic}" original paper',
                                self.request.budget, ("arxiv.org",))
            query = f"{target} {q}" if target and target.casefold() not in q.casefold() else q
            if task.focus and not self.request.legacy and self.request.budget and not self.version:
                query = task.focus
            query = task.catalogue.get("phrase") or query
            action = ("supplied" if platform == "supplied" else "standard" if self.standard_url else
                      "version" if self.version else "discover")
            if (action == "discover" and self.request.manual and self.request.budget and self.request.limit
                    and self.request.manual.routes(self.request.sites)):
                action = "manual_routes"
            reserved = int(self.registry) + int(bool(self.request.paper_title)) + int(bool(self.request.find))
            first = self.request.budget - reserved
            ceiling = self.request.read_ceiling
            if (action == "discover" and first > 1 and ceiling is not None
                    and (self.request.angles or self.request.purpose == "counterexample") and self._perspective()):
                # Keep a first read, then at most one for each explicitly requested remaining angle.
                slots = min(self.request.rounds - 1, len(self.request.angles) or 1)
                first = min(first, max(1, ceiling - slots))
            return Decision(action, query, first, self.request.sites)

        if self.standard_url or self.version:
            return halt("identifier_checked")
        if self.origin_topic and any(c["kind"] == "proposal" and c["urls"] for c in task.checks):
            return halt("proposal_located")
        if platform == "supplied":
            return halt("closed_pool")
        if self.request.manual and any(c["kind"] == "manual_entry" and c["urls"] for c in task.checks):
            return halt("manual_entry_located")
        if target and not self.request.terms and task.matches and not logs[-1].get("pending_checks"):
            return halt("target_matched")
        if self.request.terms and logs[-1].get("supported_by"):
            return halt("document_terms_located" if self.request.document else "text_located")
        ceiling = self.request.read_ceiling
        remaining = None if ceiling is None else ceiling - len(task.readings)
        if remaining is not None and remaining <= 0:
            return halt("total_read_limit")
        if not self.request.budget or self.request.limit <= 0:
            return halt("no_read_budget")
        if count >= self.request.rounds:
            return halt("round_limit")
        reports = logs[-1].get("source_reports", {})
        if (not task.remaining() and not hits and reports and not logs[-1].get("cached")
                and all(r["state"] in {"skipped", "unavailable", "restricted"} for r in reports.values())):
            return halt("no_available_sources")

        cap = max(1, self.request.budget // 2)
        if count == 1 and task.catalogue.get("records"):
            cap = min(self.request.budget, cap + self.request.budget - logs[0]["fetched"])
        if target:
            cap = 1

        if remaining is not None:
            cap = min(cap, remaining)

        if count == 1 and cap and task.frontier.project_probe and not task.originals and task.readings:
            return Decision("project_index", q, 1, ("github.com",))

        def search(action, query, **kwargs):
            if any(log["query"] == query for log in logs):
                if not task.remaining():
                    return halt("no_new_candidates")
                return Decision("remaining", query, cap, self.request.sites)
            return Decision(action, query, cap, self.request.sites, **kwargs)

        if self.origin_topic:
            if count == 1:
                return Decision("paper_origin", f'site:arxiv.org "{self.origin_topic}" "we introduce"',
                                cap, ("arxiv.org",))
            if task.remaining():
                return Decision("remaining", q, cap, ("arxiv.org",))
            return halt("no_new_candidates")
        if manual := self.request.manual:
            if any(all(manual.priority(u)) for u in task.remaining()):
                return Decision("remaining", q, cap, self.request.sites)
            sites = " ".join(f"site:{site}" for site in self.request.sites)
            probe = f'{sites} {manual.product} "{manual.series}" {manual.module} "{manual.name}"'
            return search("original", probe.strip())
        if task.writer_comparison and logs[0]["action"] == "paired_indexes":
            if count == 1:
                if ref := task.scenario_reference():
                    host, refs = ref
                    return Decision("reference_index", q, 1, (host,), host, refs)
                return Decision("discover", q, cap, self.request.sites)
            return halt("comparison_read")
        if any((origin := task.discovery[u].get("recovered_by"))
               and (not self.request.required_text or origin != "citation") for u in task.remaining()):
            return Decision("remaining", q, cap, self.request.sites)
        if self.request.document:
            if any(self.document_path(u) for u in task.remaining()):
                return Decision("remaining", q, cap, self.request.sites)
            reduced = _document_query(q)
            if (any(c.get("conflicts") for c in task.checks)
                    and any(log["query"] == reduced for log in logs)):
                # Keep the user's scope. Never submit terms or addresses from the page.
                reduced = " ".join(f'"{word}"' if word == self.request.document else word
                                   for word in reduced.split())
            return search("document", reduced)
        if self.request.required_text:
            # Use the user's own words only. A web page cannot add a new condition.
            remaining_urls = task.remaining()
            if remaining_urls and (target or self.request.symbol or platform != "web"
                                   or self._has_lead(remaining_urls)):
                return Decision("remaining", q, cap, self.request.sites)
            if platform == "web" and not target and not self.request.symbol:
                probe = _fragment_query(q, self.request.required_text)
                if probe and not any(log["query"] == probe for log in logs):
                    return search("original", probe)
            if remaining_urls:
                return Decision("remaining", q, cap, self.request.sites)
            if target and platform == "web" and not task.matches:
                # Search engines can overconstrain a title with body words. Drop
                # plain topical hints only, never operators or a site boundary.
                words = re.sub(r"(?i)(?:^|\s)site:[\w.-]+(?=\s|$)", " ", q).strip()
                if re.fullmatch(r"[\w ]+", words) and not re.search(r"\b(?:AND|OR|NOT)\b", words):
                    name = " ".join([*(f"site:{s}" for s in self.request.sites), f'"{target}"'])
                    if not any(log["query"] == name for log in logs):
                        return search("target", name)
            return search("original", logs[0]["query"] + " " + " ".join(f'"{t}"' for t in self.request.required_text))
        if target:
            query = logs[-1]["query"]
            if count == 1 and re.fullmatch(r"[\w][\w. ]*", q):
                query = f"{target.rsplit('/', 1)[-1]} in:name" if platform == "github" else f'"{target}"'
            return search("target", query)
        if platform == "web" and not self.work and task.origins:
            newer = {key for (_, key), claim in task.origins.items() if claim.get("version_relation")}
            if newer and any(candidate_key(url) in newer for url in task.remaining()):
                return Decision("remaining", q, cap, self.request.sites)
        if count == 1 and self.locator and candidate_key(self.locator) not in task.seen:
            return Decision("locator", q, cap, self.request.sites)
        if platform == "github" and (logs[-1]["action"] == "upstream" or (hits and hits[0].get("repository_hint"))):
            name = hits[0].get("repository_hint") if hits else None
            if (count == 1 and name in q.split() and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{2,99}", name)
                    and all(t == name or t.isalpha() for t in q.split())):
                known = {u.rstrip("/").casefold() for u in (*task.discovery, *task.seen)
                         if repository_matches(u, name)}
                refs = tuple(dict.fromkeys(u for _, u in task.context if repository_matches(u, name)
                                           and u.rstrip("/").casefold() not in known))
                if refs:
                    return search("upstream", f"{name} in:name", linked_name=name, references=refs)
            return search("original", q)
        catalogue = task.catalogue
        if (self.work or catalogue.get("criteria") or catalogue.get("phrase") or catalogue.get("more")
                or len(catalogue.get("records", ())) > 1):
            return search("original", q)
        # Preserve hard targets and explicit public angles. Only replace a
        # generic second-round expansion after the subject lead failed.
        if (count == 1 and task.failures and platform == "web" and self.allow_directory
                and not (self.request.sites or self.request.angles or task.named_subject or task.subjects
                         or task.targets or task.publishers or task.focus or task.aliases or task.records)
                and self.request.purpose in {"locate", "compare", "investigate"}
                and self._open_question() and not self.request.user_needs
                and not any(task.topic <= cues for cues in task.excerpts.values())
                and all(c.isalpha() or c.isspace() or c in "?？" for c in q)
                and not {"AND", "OR", "NOT"}.intersection(q.upper().split())
                and reports.get("openserp", {}).get("state") == "usable"
                and (subject := _public_subject(task))):
            return search("subject_docs", f"{subject.replace(' ', '')} official documentation", subject=subject)
        if angle := self._perspective():
            if remaining is not None and count == 1 and self.request.rounds > 2 and len(self.request.angles) == 2:
                cap = min(cap, max(1, remaining - 1))
            return search("perspective", angle)
        if count == 1 and (retry := self._named_retry(cap)):
            return retry
        if count == 1 and task.aliases:
            return search("alias", f'"{task.aliases[0]["title"]}"')
        if count == 1 and not self.request.sites and task.publishers and self.allow_directory and logs[-1]["ok"] and (missing := task.missing_manuals()):
            host = missing[0]
            if directory.paired_indexes(missing) and self.request.limit >= 2 and self.request.budget >= 4 and cap >= 2:
                return Decision("paired_indexes", q, cap, tuple(missing), host)
            refs, heading = task.manual_leads(host)
            action = "reference_index" if refs or heading else "manual"
            return Decision(action, f"site:{host} {q}", cap, (host,), host, refs, heading)
        if task.focus:
            return search("focus", task.focus if task.originals else q)
        if count == 1 and platform == "web":
            if not hits and logs[-1]["ok"]:
                return search("document", _document_query(q))
            if probe := limitation_query(q, task.statements, task.subjects):
                return search("conditions", probe)
        if task.subjects:
            return search("original", q)
        # One weak landing may still be a useful title lead. After several
        # different landings yield no passages, exhaust the original pool first.
        if task.progress() == "unresolved" and len(task.originals) > 1 and task.remaining():
            return Decision("remaining", q, cap, self.request.sites)
        # Prefer an indexed next result that preserves every cue in the
        # actual excerpts to expanding a partial CJK hit with its headline.
        if platform == "web" and is_cjk_query(q) and not task.frontier.pressure and (unread := task.remaining()):
            covered = set().union(*task.excerpts.values())
            if self._adds_topic(covered, unread[0]):
                return Decision("remaining", q, cap, self.request.sites)
        attempts = logs[-1]["fetched"]
        fetched = task.readings[-attempts:] if attempts else []
        return search("title_context", _derive_followup_query(q, fetched))

    def _has_lead(self, remaining):
        missing = set(self._sought_terms(self.task.checks))
        evidence = self.task.linked_evidence(missing)
        return any(missing.intersection(self.task.discovery[u].get("term_hints", ()))
                   or candidate_key(u) in evidence for u in remaining)


def _fragment_query(query: str, terms: tuple[str, ...]) -> str:
    """Use original-language fragments as a discovery route, without inventing translations."""
    words = query.split()
    if (not words or not all(re.fullmatch(r"(?i:site:[\w.-]+)|[\w]+", w) for w in words)
            or any(w.upper() in {"AND", "OR", "NOT"} for w in words)
            or not all(re.fullmatch(r"[\w ]+", t) for t in terms)):
        return ""
    if (any(is_cjk_query(w) for w in words) and all(t.isascii() for t in terms)
            and all(not is_cjk_query(w) or re.fullmatch(r"[\u3400-\u9fff]+", w) for w in words)):
        kept = [w for w in words if not is_cjk_query(w)]
        if kept and any(re.fullmatch(r"[A-Za-z]+", w) for w in kept):
            return " ".join([*kept, *terms])
    return " ".join([query, *(f'"{t}"' for t in terms)])


def _public_subject(task: Observation) -> str:
    """One unresolved name from public search titles, never from a page or model.

    A compact spelling on one host can identify its spaced form on another.
    This is a lead for finding a document, not a claim about ownership.
    """
    failed = {p["input_url"] for p in task.failures}
    seen = {p["input_url"] for p in task.readings}
    names = {}
    for url, (title, _) in task.previews.items():
        sources = set(task.discovery[url]["sources"])
        if not sources or not sources <= {"openserp:baidu", "openserp:bing"}:
            continue
        if "://" in title or "@" in title or len(task.topic.intersection(topic_terms(title))) < 2:
            continue
        # No operators, URLs, identifiers with digits or fragments of a token.
        words = list(re.finditer(r"(?<![A-Za-z0-9_./:@=+-])[A-Za-z]{3,24}(?![A-Za-z0-9_./:@=+-])", title))
        for i, word in enumerate(words):
            forms = [word[0]]
            if i and title[words[i-1].end():word.start()] == " ":
                forms.append(title[words[i-1].start():word.end()])
            for form in forms:
                key = form.replace(" ", "").lower()
                if 5 <= len(key) <= 24 and key not in task.question.replace(" ", "").casefold():
                    names.setdefault(key, set()).add((url, i, form))
    leads, joined = [], set()
    for variants in names.values():
        urls = {u for u, _, _ in variants}
        if not failed.intersection(urls) or (seen - failed).intersection(urls):
            continue
        hosts = {(urlsplit(u).hostname or "").removeprefix("www.") for u in urls}
        forms = {s for _, _, s in variants}
        if len(hosts) < 2 or not any(" " not in s for s in forms):
            continue
        # Real mixed case must occur inside a word: joining two ordinary
        # title-case words must not manufacture a product. Retain the spaced
        # spelling for matching both forms, regardless of result order.
        if not any(distinctive_project(word) for form in forms for word in form.split()):
            continue
        if len({s.index(" ") for s in forms if " " in s}) > 1:
            return ""
        leads.append((min(forms, key=lambda s: (" " not in s, s)), variants))
        for u, i, form in variants:
            if " " in form:
                joined.update(((u, i - 1), (u, i)))
    # A token seen only inside an attested two-word spelling is not a
    # second project. A separate occurrence still makes the lead ambiguous.
    unique = [s for s, hits in leads if " " in s or any((u, i) not in joined for u, i, _ in hits)]
    return unique[0] if len(unique) == 1 else ""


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
