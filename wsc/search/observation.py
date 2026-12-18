"""Task-local observations. Only search results can introduce fetch targets."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlsplit

from wsc.fetch.distill import has_visible_text
from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.search import directory
from wsc.search.aliases import compare_titles, identifiers, locate_title
from wsc.search.brief import _terms, passage
from wsc.search.bridges import method_link, operation_profile
from wsc.search.comparison import cited_candidate, compare_sources
from wsc.search.criteria import version_request
from wsc.search.fusion import candidate_key, requested_title
from wsc.search.frontier import LeadFrontier
from wsc.search.provenance import preferred, relative_references, trace
from wsc.search.qualifications import (
    aligned_items, compare_statements, comparison_subjects, decision_note, other_scenario,
    side_by_side, statements,
)
from wsc.search.sections import main_heading, section_topic, topic_terms


def mentions_subject(name: str, *fields: str) -> bool:
    """A public spelling can be spaced or compact. Never match a domain substring."""
    if not name.strip():
        return False
    for field in fields:
        value = field.casefold()
        for spelling in dict.fromkeys((name.casefold(), name.replace(" ", "").casefold())):
            mention = locate_title(value, spelling, exact=True, whole=True, name_only=True)
            if mention and not mention.get("link_only"):
                return True
    return False


def _usable(page: dict[str, Any]) -> bool:
    return (not page.get("error") and 200 <= int(page.get("status") or 0) < 300
            and has_visible_text(page.get("markdown") or "")
            and (page.get("meta") or {}).get("text_quality") not in {"low", "incomplete"})


def arxiv_version(query: str) -> str:
    """Only an explicit modern version identifies one specific abstract."""
    return version_request(query)


def verify_version(page: dict[str, Any], version: str, url: str) -> bool:
    # Submission history also lists earlier versions. Require the pinned
    # landing and the page's own identifier, not a mention or a link.
    return (page["url"] == url and (page.get("meta") or {}).get("final_url") == url
            and page["title"].startswith(f"[{version}]")
            and bool(re.search(r"(?m)^\s*(?:\*\*)?arXiv:" + re.escape(version) + r"(?:\*\*|\s|$)",
                               page["markdown"][:600])))


def _record_candidate(hit: dict, question: str) -> bool:
    """A stable-looking record path is a reason to read, never proof of origin."""
    try:
        path = unquote(urlsplit(hit["url"]).path)
    except ValueError:
        return False
    if not re.search(r"/(?:artworks?|works?|objects?|records?|items?|collections?(?:/search)?)/"
                     r"(?=[\w.-]*\d)[\w.-]+(?:/|$)", path, re.I):
        return False
    terms = set(_terms(question))
    visible = set(_terms(str(hit.get("title") or "")))
    return len(visible & terms) >= 2 and terms <= visible | set(_terms(path))


class EvidenceGraph:
    """One research request, no cross-task state, no implicit link traversal."""

    def __init__(self, query: str, *, target: str = "", platform: str = "web",
                 catalogue: dict | None = None):
        self.title = requested_title(target or query)
        self.question = query
        self.rounds: list[dict] = []
        self.readings: list[dict] = []
        self.failures: list[dict] = []
        self.last_hits: list[dict] = []
        self.checks: list[dict] = []
        self.catalogue = catalogue or {}
        self.subjects = (comparison_subjects(query) if not target and platform in {"web", "supplied"}
                         and not catalogue else ())
        self.publishers = directory.publishers(query, self.subjects) if platform == "web" else {}
        self.writer_comparison = ()
        if directory.covers_pair(self.publishers):
            from wsc.search.connectors.writers import topics
            self.writer_comparison = topics(query)
        self.frontier = LeadFrontier()
        self.artifacts: dict[int, dict] = {}
        self.anchors: dict[str, dict] = {}
        self.relations: list[dict] = []
        self.claims: dict[str, dict] = {}
        self.deferred = self.frontier.deferred
        self.aliases: list[dict[str, str]] = []
        self.passages: list[dict[str, Any]] = []
        self.passage_errors: list[dict] = []
        self.manual_entries: list[dict] = []
        self.statements: list[dict] = []
        self.probe = ""
        self.target = target
        self.platform = platform
        self.discovery = self.frontier.discovery
        self.targets: set[str] = set()
        self.reserve = self.frontier.reserve
        self.records: set[str] = set()
        self.seen = self.frontier.seen
        self.links: dict[str, str] = {}
        self.originals: dict[str, dict[str, Any]] = {}
        self.origins: dict[tuple[str, str], dict] = {}
        self.landings: dict[str, dict] = {}
        self.matches: list[str] = []
        self.attempted = self.frontier.attempted
        self.topic = (topic_terms(query) if platform == "web" and not target and not self.catalogue.get('records')
                      and not self.catalogue.get("criteria")
                      and not re.search(r"(?:^|\s)(?:-|NOT\s|OR\s)", query) else set())
        # A conversational prefix can be mistaken for a name (e.g. "DO").
        # Keep every content word and retain the original query for fallback.
        plain = re.fullmatch(r"(?i:how (?:do|does|can|did|will)) ([a-zA-Z0-9 ]+)\?", query)
        self.focus = ""
        self.unmatched: list[str] = []
        self.profiles: dict[str, tuple] = {}
        if plain and not self.subjects and len(topic_terms(plain[1])) >= 3 and self.topic:
            self.focus = plain[1].strip()
            self.topic = topic_terms(self.focus)
        self.hints: dict[str, set[str]] = {}
        self.previews: dict[str, tuple[str, str]] = {}
        self.excerpts: dict[str, set[str]] = {}
        self.probes: dict[str, list[str]] = {}
        self.context: dict[tuple[str, str], dict[str, Any]] = {}
        self.conditions: dict[str, list[dict]] = {}
        self.named_subject = ""

    def progress(self) -> str:
        """Conservative evidence state shared by the next decision and delivery."""
        if self.matches or self.catalogue.get("records"):
            return "candidate"
        if self.passages:
            return "passages"
        return "unresolved"

    def finish_round(self, log: dict, hits: list[dict], pages: list[dict]) -> None:
        """Record every attempt, including rejected reads, once and in request order."""
        failed = 0
        for page in pages:
            if _usable(page) or page.get("verified_metadata"):
                continue
            failed += 1
            self.failures.append({
                "url": page.get("url"), "input_url": page.get("input_url", page.get("url")),
                "engine": page.get("engine"), "status": page.get("status"),
                "error": page.get("error") or (page.get("meta") or {}).get("text_quality") or "empty_content",
            })
        self.readings.extend(pages)
        self.last_hits = hits
        self.rounds.append(dict(log, fetched=len(pages), failed=failed, progress=self.progress(), passages=len(self.passages),
                                cited=len(self.originals), unread=len(self.remaining())))

    def read_ledger(self, spec):
        """Join the ordered attempts to the citation graph without rereading anything."""
        citations = {candidate_key(a["url"]): i for i, a in self.artifacts.items()}
        receipts, first = [], {}
        failed = 0
        for turn in self.rounds:
            for _ in range(turn["fetched"]):
                page = self.readings[len(receipts)]
                source = page.get("input_url") or page["url"]
                route = self.discovery.get(source, {})
                index = len(receipts) + 1
                remaining = None if spec.read_ceiling is None else spec.read_ceiling - index
                row = dict(attempt=index, round=turn["round"], action=turn["action"],
                           input_url=scrub_credentials(source), url=scrub_credentials(page["url"]),
                           status=page.get("status"),
                           rank=route.get("rank"), providers=list(route.get("sources", ())),
                           reason=route.get("reason", "rank" if route else "reserved"),
                           remaining_total=remaining)
                if "after_failure" in route:
                    row["after_failure"] = route["after_failure"]
                if page.get("verified_metadata"):
                    row["state"] = "metadata"
                elif not _usable(page):
                    failed += 1
                    row.update(state="failed", failure=failed)
                elif citation := citations.get(candidate_key(page["url"])):
                    row.update(state="cited", citation=citation)
                else:
                    row["state"] = "unmatched"
                receipts.append(row)
                first.setdefault(candidate_key(source), row)
        inputs, origins = [], {}
        for n, url in enumerate(spec.sources, 1):
            key = candidate_key(url)
            attempt = first.get(key)
            item = dict(index=n, url=scrub_credentials(url), state="unread")
            previous = origins.setdefault(key, n)
            if previous != n:
                item["same_as"] = previous
            if attempt:
                item.update(attempt=attempt["attempt"], state=attempt["state"])
                if "citation" in attempt:
                    item["citation"] = attempt["citation"]
            inputs.append(item)
        return dict(attempts=receipts, inputs=inputs)

    def _matches(self, url: str, title: str) -> bool:
        if self.target and self.platform == "github":
            # An owner/repo is more specific than a repository name. Neither
            # proves ownership of a project with the same name.
            match = re.fullmatch(r"https://github\.com/([\w.-]+/([\w.-]+))/?", url, re.I | re.ASCII)
            return bool(match and self.target.casefold() in {v.casefold() for v in match.groups()})
        return bool(self.title and " ".join(title.split()) == self.title)

    def offer(self, hit: dict[str, Any], query: str, rank: int, turn: int) -> None:
        url = str(hit["url"])
        sources = hit.get("sources") or ([hit["source"]] if hit.get("source") else [])
        eligible = url in self.discovery and url not in self.deferred
        self.discovery.setdefault(url, {"query": query, "rank": rank, "round": turn, "sources": sources})
        if self.conditions:
            preview = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"[:2048].casefold()
            hints = self.discovery[url].setdefault("need_hints", [])
            hints.extend(n for n in self.conditions if n not in hints and n.casefold() in preview)
        if len(self.topic) > 1:
            sample = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
            self.hints[url] = self.topic.intersection(_terms(sample[:2048]))
            snippet = str(hit.get("snippet") or "")
            title = str(hit.get("title") or "").strip()
            if title and len(title) <= 512:
                self.previews[url] = (title, " ".join(snippet.split()) if 48 <= len(snippet) <= 2048 else "")
            else:
                self.previews.pop(url, None)
        if hit.get("selection_reason") and not eligible:
            self.discovery[url]["selection_reason"] = hit["selection_reason"]
        if hit.get("directory"):
            self.discovery[url].update(directory=hit["directory"], entry=hit["entry"])
        if self.platform == "github" and hit.get("repo_match"):
            # Keep the original query and rank, and add later corroboration
            # independently of when this URL first entered the queue.
            route = self.discovery[url]
            if not eligible:
                route.update({k: hit[k] for k in ("repo_match", "repository_hint", "match_scope", "is_fork")
                              if k in hit})
            if hit.get("unresolved_links"):
                route["unresolved_links"] = list(dict.fromkeys(
                    [*route.get("unresolved_links", ()), *hit["unresolved_links"]]))[:3]
        if self.catalogue.get("records") and not self.catalogue.get("criteria"):
            # Keep weak matches visible, but do not read a dictionary entry for
            # one word of a known multi-word name. A later, stronger hit can revive it.
            terms = set(_terms(self.question))
            sample = f"{hit.get('title', '')} {hit.get('snippet', '')}"
            record = any(url.rstrip("/") == "https://www.moma.org/collection/works/" + row["object_id"]
                         for row in self.catalogue["records"])
            if record:
                self.records.add(url)
            elif (len(terms) > 1 and (sample.strip() or url in self.deferred)
                  and len(terms.intersection(_terms(sample))) < 2
                  and not eligible):
                self.deferred.add(url)
                return
            self.deferred.discard(url)
        if self._matches(url, str(hit.get("title") or "")):
            self.targets.add(url)
        if self.platform == "web" and not self.target and _record_candidate(hit, self.question):
            self.records.add(url)
        # A shared snippet is only a display grouping. Even a readable
        # representative does not prove that all other pages are identical.
        for other in hit.get("also_seen_at", ()):
            if self.target and self._matches(other, str(hit.get("title") or "")):
                self.targets.add(other)
            self.discovery.setdefault(other, {"query": query, "rank": rank, "round": turn, "sources": [],
                                              "reason": "matching_snippet", "alternative_to": url})

    def retain(self, entry: dict, query: str, turn: int, *, document: bool):
        url = entry["url"]
        key = candidate_key(url)
        if key not in self.seen and url not in self.discovery:
            self.reserve.setdefault(key, dict(query=query, round=turn, document_hint=document, **entry))

    def reconsider(self):
        """Reopen only a provider result supported by the request or by a read source."""
        if not self.reserve:
            return
        declared = {k for _, k in self.origins}
        cited = {k for _, k in self.context}
        visible = {candidate_key(u) for u in self.discovery}
        for key, entry in list(self.reserve.items()):
            if key in self.seen or key in visible:
                del self.reserve[key]
                continue
            url = entry["url"]
            direct = entry["document_hint"] or self._matches(url, entry["title"])
            if not direct and key not in declared and key not in cited:
                continue
            self.offer(entry, entry["query"], entry["provider_rank"], entry["round"])
            self.discovery[url].update(provider_rank=entry["provider_rank"], rank_basis="provider",
                                       document_hint=entry["document_hint"], recovered_round=len(self.rounds) + 1,
                                       recovered_by="request" if direct else "declaration" if key in declared else "citation")
            del self.reserve[key]

    def remaining(self) -> list[str]:
        return self.frontier.remaining()

    def named_lead(self, *, condition=False) -> str:
        """Prefer a hint for the requested text. A name alone cannot fill a specific gap."""
        name = self.named_subject.casefold()
        fallback = ""
        for u in self.remaining():
            if set(self.frontier.conditions).intersection(self.discovery[u].get("need_hints", ())):
                return u
            if not condition and not fallback and name in self.hints.get(u, ()):
                fallback = u
        return fallback

    def linked_evidence(self, missing: set[str]) -> set[str]:
        """A menu destination alone says nothing about the missing text."""
        return {key for (_, key), point in self.context.items()
                if any(locate_title(point["excerpt"], term, exact=True) for term in missing)}

    def manuals(self) -> dict[str, dict]:
        """Keep publisher conditions separate from other, often translated, accounts."""
        verified = {p["url"] for p in self.originals.values()
                    if (p.get("meta") or {}).get("final_url") == p["url"]}
        result = {}
        for name, host in self.publishers.items():
            rows = [p for p in self.statements if p["url"] in verified and directory.manual(p["url"], host)]
            result[name] = {"host": host, **side_by_side(rows, (name,))[0]}
        return result

    def scenarios(self, rows):
        for item in rows:
            if point := item.get("qualification"):
                body = self.originals[candidate_key(point["url"])]["markdown"]
                if other := other_scenario(body, point, self.subjects):
                    yield other

    def scenario_reference(self):
        """Return a same-publisher lookup key, not a URL to fetch."""
        for point in self.scenarios(self.manuals().values()):
            host = self.publishers[point["subject"]]
            for link in re.finditer(r"\]\((https://[^)\s]+)\)", point["excerpt"]):
                url = link[1].partition("#")[0]
                if not directory.manual(url, host):
                    continue
                ref = {"from": point["url"], "mentioned": url, "start": point["start"] + link.start(1)}
                return host, {url: ref, url.removesuffix(".html"): ref}

    def missing_manuals(self) -> list[str]:
        missing = [r["host"] for r in self.manuals().values() if "qualification" not in r]
        return sorted(missing, key=lambda h: any(directory.manual(p["url"], h) for p in self.originals.values()))

    def manual_leads(self, host: str) -> tuple[dict, dict | None]:
        name = next(n for n, h in self.publishers.items() if h == host)
        refs = directory.references(host, self.originals.values(), self.statements, name)
        if directory.has_index(host):
            for row in self.manuals().values():
                if row["host"] != host and (point := row.get("qualification")):
                    page = self.originals[candidate_key(point["url"])]
                    if heading := section_topic(page["markdown"], point["start"]):
                        return refs, {"from": page["url"], **heading}
        return refs, None

    def _lead(self, pending, *, replace: str = "") -> tuple[str, list[str]] | None:
        """Prefer additional query coverage, anchored in what we already read."""
        covered = set().union(*self.excerpts.values())
        if not covered or self.topic <= covered:
            return None
        # After only one read the next ranked source wins ties. Only consider
        # replacing a preview whose topic cues all repeat the actual excerpt.
        prior = self.hints.get(replace, set())
        if replace and (not prior or not prior <= covered):
            return None
        best = None
        score = (0, 0, False)
        for url in pending:
            hint = self.hints.get(url)
            if not hint or not hint & covered or candidate_key(url) in self.seen:
                continue
            gain = hint - covered
            rank = len(gain), len(hint & covered), bool(set(self.discovery[url]["sources"]) - self.attempted)
            if gain and rank > score:
                try:
                    if scrub_credentials(url) != url or validate_public_url(url, resolve_dns=False)[0] != url:
                        continue
                except ValueError:
                    continue
                if replace:
                    title, snippet = self.previews.get(url, ("", ""))
                    # Contradictory material can fill a gap too. A preview
                    # earns a read, never a finding or a semantic verdict.
                    words = set(_terms(snippet))
                    if (not prior <= hint or len(hint & covered) < 2
                            or not covered.intersection(_terms(title))
                            or not words & covered or not words & gain):
                        continue
                best, score = (url, sorted(gain)), rank
        return best

    def _topic_title(self, diverse, pending):
        """Compare only the next two competing routes. Never search the tail for a keyword match."""
        if (diverse not in self.previews or diverse in self.targets or diverse in self.records
                or self.frontier.exploring or self.frontier.pressure or len(self.hints[diverse]) != 1
                or self.previews[diverse][0].casefold() not in self.topic):
            return
        covered = set().union(*self.excerpts.values())
        if len(covered) < 2 or covered == self.topic:
            return
        choices = (url for url in pending if candidate_key(url) not in self.seen)
        first, second = next(choices, None), next(choices, None)
        if diverse not in (first, second):
            return
        # One broad cue from a new channel competes with a complete heading
        # from the previously read channel. A snippet alone cannot displace it.
        other = second if diverse == first else first
        if (other in self.previews and self.attempted.intersection(self.discovery[other]["sources"])
                and self.topic.issubset(_terms(self.previews[other][0]))):
            return other

    def _different_preview(self, first, pending):
        """One last read. Keep every candidate, including apparent copies."""
        if first not in self.previews or first in self.targets or first in self.records:
            return
        title, snippet = self.previews[first]
        if (len(snippet) < 48 or len(self.hints[first]) < 2 or "…" in snippet or "..." in snippet
                or re.match(r"https?://(?:arxiv\.org|doi\.org|www\.rfc-editor\.org)/", first, re.I)):
            return
        pages = list(self.originals.values())
        same_title = [p for p in pages if (p.get("title") or self.previews.get(p.get("input_url"), ("", ""))[0]) == title]
        if not same_title:
            return
        bodies = {p["url"]: " ".join(p["markdown"][:96000].split()) for p in pages}
        source = next((p["url"] for p in same_title if snippet in bodies[p["url"]]), None)
        if not source:
            return
        for url in pending:
            if url not in self.previews or candidate_key(url) in self.seen:
                continue
            other = self.previews[url][1]
            if (len(other) >= 48 and self.hints[first] <= self.topic.intersection(_terms(other))
                    and all(other not in text for text in bodies.values())):
                return url, source

    def batches(self, fresh: list[str], cap: int, *, perspective=False):
        """Keep the last choice open only when there is competition for it."""
        reserve = int(cap > 1 and (bool(self.reserve) or len(self.remaining()) > cap))
        yield self.plan(fresh, cap - reserve, perspective=perspective)
        if reserve:
            yield self.plan(fresh, 1, reserved=True)

    def plan(self, fresh: list[str], cap: int, *, reserved: bool = False,
             missing: tuple[str, ...] = (), manual_hint: str = "", perspective=False) -> list[str]:
        """Protect one exact lead, then a corroborating path, then breadth."""
        pending = dict.fromkeys(u for u in [*fresh, *self.discovery]
                                if candidate_key(u) not in self.seen and u not in self.deferred)
        chosen: list[str] = []
        providers = self.attempted
        if self.focus:
            pending = dict.fromkeys(sorted(pending, key=lambda u: -len(self.hints.get(u, ()))))

        def take(url: str, reason: str = "") -> None:
            if len(chosen) >= cap or candidate_key(url) in self.seen:
                return
            self.seen.add(candidate_key(url))
            chosen.append(url)
            providers.update(self.discovery[url]["sources"])
            if reason:
                self.discovery[url]["reason"] = reason

        if cap and self.named_subject and self.unmatched and not self.originals and (lead := self.named_lead()):
            take(lead, "named_candidate")
        if perspective and cap:
            # An unrelated old host must not displace the only result of a new public query.
            # If it offered no untried URL, use the original queue as usual.
            leads = [u for u in fresh if u in pending]
            if leads:
                nominated = self.frontier.next_suggestion(leads)
                lead = nominated or self.frontier.new_host(leads) or leads[0]
                take(lead, "perspective")
                if nominated:
                    self.discovery[lead]["proposal"] = self.frontier.suggestions[lead]
                if cap == 1:
                    return chosen
        if manual_hint and manual_hint in pending and cap == 1:
            take(manual_hint, "manual_entry")
            return chosen
        if missing and cap:
            # Keep a strong identity hint ahead of a snippet about another object.
            pool = [u for u in pending if u in self.targets or self.discovery[u].get("document_hint")] or pending
            wanted = set(missing)

            def score(u):
                hinted = self.discovery[u].get("term_hints", ())
                return len(wanted.intersection(hinted)), len(hinted)

            lead = max(pool, key=score, default=None)
            if lead and score(lead)[0]:
                take(lead, "pending_terms")
                self.discovery[lead]["sought"] = [t for t in missing if t in self.discovery[lead]["term_hints"]]

        if not self.matches and len(chosen) < cap:
            exacts = [u for u in pending if (u in self.targets or self.discovery[u].get("document_hint"))
                      and candidate_key(u) not in self.seen]
            newer = {key for (_, key), claim in self.origins.items() if claim.get("version_relation")}
            exact = next((u for u in exacts if candidate_key(u) in newer), None)
            if not exact:
                exact = next((u for u in exacts if candidate_key(u) in self.links), None)
            if not exact and exacts:
                exact = exacts[0]
            if exact:
                take(exact, "target_candidate")
                if candidate_key(exact) in self.links:
                    self.discovery[exact]["linked_from"] = self.links[candidate_key(exact)]
        # A preferred display URL may refer to a different edition. Keep a
        # directly relevant cited passage ahead of such a hint.
        references = {key for _, key in self.context}
        subject = self.question[:512]
        if self.probe:
            subject = re.sub(r"(?i)(?:^|\s)site:\S+", " ", subject)
        terms = set(_terms(subject))
        relevant = {}
        for (_, key), ctx in self.context.items():
            count = len(terms.intersection(_terms(ctx["excerpt"])))
            if count:
                relevant[key] = max(count, relevant.get(key, 0))

        def linked_to(keys):
            candidates = (u for u in pending if candidate_key(u) not in self.seen and candidate_key(u) in keys)
            if self.probe and keys is relevant:
                return max(candidates, key=lambda u: relevant[candidate_key(u)], default=None)
            return next(candidates, None)

        if self.origins and len(chosen) < cap and self.platform == "web" and not self.target:
            upstream = preferred(self.origins, pending, self.seen)
            if upstream:
                u, claim = upstream
                if claim["kind"] != "canonical" or not linked_to(relevant):
                    take(u, "declared_source")
                    self.discovery[u].update(linked_from=claim["from"], declaration=claim["kind"])
        if reserved and not chosen and self.topic:
            candidates = (u for u in pending if len(self.hints.get(u, ())) >= 2)
            if cited := cited_candidate(list(self.originals.values()), candidates):
                url, identifier, sources = cited
                take(url, "shared_reference")
                self.discovery[url].update(identifier=identifier, cited_by=sources)
        linked = (linked_to(self.linked_evidence(missing)) if missing
                  else linked_to(relevant) or linked_to(references))
        if not missing and not linked and not self.context:
            linked = next((u for u in pending if candidate_key(u) not in self.seen
                           and candidate_key(u) in self.links), None)
        if linked and len(chosen) < cap:
            take(linked, "linked_candidate")
            self.discovery[linked]["linked_from"] = self.links[candidate_key(linked)]
        if reserved and not chosen and not any(candidate_key(u) in self.seen for u in self.records):
            record = next((u for u in pending if u in self.records), None)
            if record:
                take(record, "numbered_record_candidate")
        if (self.frontier.conditions and not chosen and self.originals
                and (reserved or (cap == 1 and self.named_subject))):
            # Only an exact, still unlocated phrase is eligible for this
            # reserved slot. A search snippet is never the witness.
            gaps = {n for n in self.frontier.conditions
                    if not any(not p.get("link_only") for p in self.conditions.get(n, ()))}
            if gaps:
                for url in pending:
                    sought = [n for n in self.discovery[url].get("need_hints", ()) if n in gaps]
                    if sought and candidate_key(url) not in self.seen:
                        take(url, "pending_criterion")
                        self.discovery[url]["sought"] = sought
                        break
        # A soft nomination must not displace the first ranked lookup on a
        # precision task. An exploration task may spend its first slot on it.
        if (len(chosen) < cap and (chosen or self.readings or self.frontier.exploring)
                and (nominated := self.frontier.next_suggestion(pending))):
            take(nominated, "proposed_lead")
            self.discovery[nominated]["proposal"] = self.frontier.suggestions[nominated]
        # With one observation compare against the actual fallback below,
        # after all stronger routing signals have had their turn.
        if reserved and not chosen and cap and len(self.originals) > 1 and (lead := self._lead(pending)):
            url, terms_to_check = lead
            take(url, "uncovered_terms")
            self.probes[url] = terms_to_check
        # Keep ranking order except for the last slot when earlier reads
        # all come from the same providers. This is a lead, not proof.
        for url in pending:
            if len(chosen) == cap:
                break
            if candidate_key(url) in self.seen:
                continue
            if len(chosen) + 1 == cap:
                if self.frontier.exploring and (alternative := self.frontier.new_host(pending)):
                    take(alternative, "unread_host")
                    break
                # After failure, protect a ranked topic lead. Without a cue,
                # another provider still gives an independent route to try.
                alternative = None
                if providers and (self.originals or chosen or self.frontier.exploring or not self.hints.get(url)):
                    alternative = next((u for u in pending if candidate_key(u) not in self.seen
                                        and set(self.discovery[u]["sources"]) - providers), None)
                first = alternative or url
                lead = reserved and alternative and self._topic_title(first, pending)
                if lead:
                    first = lead
                if reserved and (option := self._different_preview(first, pending)):
                    other, source = option
                    take(other, "different_preview")
                    self.discovery[other].update(repeated_rank=self.discovery[first]["rank"], repeated_in=source)
                elif (not chosen and first not in self.targets and first not in self.records
                      and (swap := self.frontier.alternate(first, pending, self.hints))):
                    other, cause = swap
                    take(other, "read_feedback")
                    self.discovery[other]["after_failure"] = cause
                elif alternative:
                    reason = "additional_provider" if first != url else ""
                    take(first, "topic_title" if lead else reason)
                elif (reserved and not chosen and len(self.originals) == 1
                      and not self.frontier.exploring and not self.frontier.pressure
                      and first not in self.targets and first not in self.records
                      and (probe := self._lead(pending, replace=first))):
                    other, terms_to_check = probe
                    take(other, "uncovered_terms")
                    self.probes[other] = terms_to_check
                else:
                    take(url)
                break
            take(url)
        return chosen

    def register_landing(self, page):
        """One citation per landing, retaining every requested address."""
        key = candidate_key(page["url"])
        original = self.originals.setdefault(key, page)
        requested = page.get("input_url") or page["url"]
        route = {"url": original["url"], "input_url": requested, "final": (page.get("meta") or {}).get("final_url")}
        self.landings.setdefault(key, route)
        self.landings[candidate_key(requested)] = route
        return original is page

    def observe(self, page: dict[str, Any], version: str = "", *, section: dict | None = None, manual=None) -> None:
        """Called only for readable, in-scope pages."""
        url = page["url"]
        key = candidate_key(url)
        requested = page.get("input_url") or url
        self.seen.update((key, candidate_key(requested)))
        declarations = page.pop("_declarations", ())
        if key in self.originals:
            self.register_landing(page)
            return
        text = page["markdown"]
        subject = self.named_subject or self.discovery.get(requested, {}).get("subject_hint")
        heading = main_heading(text) if self.conditions or subject else None
        # A rejected landing consumes a read, but cannot satisfy a probe or
        # leave a provisional profile behind for the next page.
        probe = self.frontier.project_probe and not self.rounds
        title = page.get("title") or ""
        start = heading["start"] if heading else 0
        matched = not subject or mentions_subject(subject, title, text[start:])
        if probe and matched:
            matched = bool(self.topic.intersection(_terms(title + "\n" + text[:96000])))
        profile = operation_profile(page, self.topic, self.focus) if self.focus and matched else None
        if not matched or (self.focus and not profile):
            if requested not in self.unmatched:
                self.unmatched.append(requested)
            return
        if profile:
            self.profiles[url] = profile
        if probe:
            self.frontier.project_probe = ""
        found = {}
        for term in self.conditions:
            match = locate_title(text, term, exact=True, whole=True,
                                 body_start=heading["end"] if heading else 0)
            if match and text[match["start"]:match["end"]] == match["excerpt"]:
                found[term] = match
        if not self.register_landing(page):
            return
        for term, match in found.items():
            self.conditions[term].append({"url": url, **match})
        if section:
            self.passages.append({"url": url, **section})
            return
        for claim in declarations:
            self.origins[url, claim["key"]] = {"from": url, **claim}
        self.aliases.extend(page.get("language_titles", ()))
        if manual:
            if entry := manual.locate(page):
                self.manual_entries.append(entry)
            return
        selected = passage(text, self.focus or self.question)
        if selected and "error" in selected:
            self.passage_errors.append({"url": url, "reason": selected["error"]})
        elif selected:
            self.passages.append({"url": url, **selected})
            if self.topic:
                # Match displayed Markdown excerpts only, not search snippets or headings.
                extra = selected.get("additional", {}).get("excerpt", "")
                self.excerpts[requested] = self.topic.intersection(_terms(selected["excerpt"] + "\n" + extra))
        if (not version and self.platform in {"web", "supplied"} and not self.target
                and not self.catalogue.get("records") and not (selected or {}).get("error")):
            # A named object's chapter includes its sibling subsections.
            # Loose topic overlap cannot restrict a whole-document comparison.
            body = page["markdown"]
            start = 0
            for chapter in reversed((selected or {}).get("section", ())):
                title = chapter["title"]
                if re.fullmatch(r"\w[\w.-]+(?:\s+v?\d+(?:\.\d+)*)?", title, re.I) and re.search(
                        rf"(?<!\w){re.escape(title)}(?!\w)", self.question, re.I):
                    start = chapter["start"]
                    body = body[start:chapter["end"]]
                    break
            if found := statements(body, self.question, subjects=self.subjects):
                for points in found.values():
                    for point in points:
                        point["start"] += start
                        point["end"] += start
                self.statements.append({"url": url, **found})
        if version or self._matches(url, str(page.get("title") or "")):
            self.matches.append(url)
        for dest, proof in relative_references(page):
            if dest != key:
                self.links[dest] = url
                self.context.setdefault((url, dest), proof)
        for link in page.get("links") or []:
            if isinstance(link, str):
                dest = candidate_key(link)
                if dest == key:
                    continue
                if not link or len(link) > 400:
                    continue
                # Keep a bounded witness before the ordinary 6000-character
                # page preview is clipped. Do not send the URL to a fetcher.
                text = page["markdown"]
                if link not in text:
                    self.links.setdefault(dest, url)
                    continue
                for match in re.finditer(re.escape(link) + r"""(?=$|[\s)\]>"'])""", text):
                    pos = match.start()
                    if pos and text[pos - 1] not in " \t\r\n(<\"'":
                        continue
                    start = max(text.rfind("\n", 0, pos) + 1, pos - 240)
                    end = text.find("\n", pos)
                    end = min(end if end >= 0 else len(text), pos + len(link) + 120)
                    # A standalone navigation link or linked logo establishes a
                    # route, not a passage explaining the relationship.
                    line = text[start:end].strip()
                    label = line.removesuffix("](" + link + ")")
                    if line == link or (label != line and re.fullmatch(
                        r"(?:[-*+]\s+)?\[(?:[^\[\]]*|!\[[^\]]*\]\([^)]+\))", label
                    )):
                        continue
                    if (url, dest) not in self.context:
                        self.links[dest] = url
                        self.context[url, dest] = {"start": start, "end": end,
                                                   "excerpt": scrub_credentials(text[start:end])}
                    break

    def summary(self, version: str, budget: int) -> dict[str, Any]:
        unread = self.remaining()
        direct, related = [], []
        for page in self.originals.values():
            url = page["url"]
            if url in self.matches:
                basis = "verified_version" if version else "title_only"
                if self.target and self.platform == "github":
                    basis = "repository_name"
                direct.append({"url": url, "basis": basis})
            referring = self.links.get(candidate_key(page["input_url"])) or self.links.get(candidate_key(url))
            if referring and referring != url:
                related.append({"from": referring, "to": url, "basis": "page_link"})
        gaps = []
        gaps.extend(dict.fromkeys(row["reason"] for row in self.passage_errors))
        if version and not direct:
            gaps.append("version_unverified")
        elif self.target and not direct:
            gaps.append("target_not_found")
        elif self.target and direct and (self.platform != "github" or "/" not in self.target):
            gaps.append("identity_unverified")
        elif self.targets and not direct:
            gaps.append("title_unconfirmed")
        if any(r["pending_sources"] for r in self.rounds):
            gaps.append("pending_sources")
        if any(not r["ok"] for r in self.rounds):
            gaps.append("search_failed")
        if not self.originals:
            gaps.append("no_readable_evidence")
        if unread:
            gaps.append("unread_candidates")
        stop = ("no_fetch_budget" if not budget else "version_verified" if version and direct
                else "name_matched" if self.target and direct
                else "budget_reached" if unread else "no_more_candidates")
        evidence = {"direct": direct, "related": related, "gaps": gaps, "unread": unread, "stop": stop}
        if self.unmatched:
            evidence["unmatched_reads"] = self.unmatched
            gaps.append("topic_unverified")
        if self.passage_errors:
            evidence["passage_errors"] = self.passage_errors
        if self.deferred:
            evidence["weak_matches"] = [url for url in self.discovery if url in self.deferred]
        if self.target:
            evidence["target"] = self.target
        # Keep both ends and the actual passage. The relationship is a lead,
        # not a second independent confirmation or a claim of authorship.
        if self.origins and (rows := trace(self.origins, self.discovery, self.seen, self.landings)):
            evidence["source_traces"] = rows
        discoveries = []
        for (origin, link), proof in self.context.items():
            item = self.landings.get(link)
            if not item or item["url"] == origin:
                continue
            if self.target and (item["url"] in self.matches) == (origin in self.matches):
                continue
            discoveries.append({"from": origin, "to": item["url"], "input_url": item["input_url"],
                                "basis": "page_link", **proof})
        evidence["discoveries"] = discoveries
        evidence["passages"] = self.passages
        lead = self._lead(unread)
        if self.probes or lead:
            checks = [{"input_url": u, "sought": words,
                       "found": sorted(self.excerpts.get(u, set()).intersection(words))}
                      for u, words in self.probes.items()]
            evidence["coverage"] = {"checks": checks, "basis": "excerpt_terms"}
            if lead:
                evidence["coverage"]["next"] = {"url": lead[0], "terms": lead[1]}
        if self.subjects:
            rows = side_by_side(self.statements, self.subjects)
            if self.statements:
                evidence["options"] = rows
            if self.publishers:
                manuals = self.manuals()
                evidence["manuals"] = list(manuals.values())
                for check in self.checks:
                    if check["kind"] == "writer_limits":
                        evidence["writer_limits"] = check["points"]
                if any("qualification" not in item for item in manuals.values()):
                    gaps.append("missing_manual_conditions")
            pages = list(self.originals.values())
            if self.publishers:
                by_host = [[p for p in pages if (p.get("meta") or {}).get("final_url") == p["url"]
                            and directory.manual(p["url"], h)] for h in self.publishers.values()]
                pages = [group[0] for group in by_host if len(group) == 1]
            if paired := aligned_items(pages, self.question, self.subjects):
                evidence["aligned_items"] = paired
            if scenarios := list(self.scenarios(evidence.get("manuals", rows))):
                evidence["other_scenarios"] = scenarios
                for page in self.originals.values():
                    reference = self.discovery.get(page.get("input_url"), {}).get("reference")
                    if not reference or page["url"] != (page.get("meta") or {}).get("final_url"):
                        continue
                    for case in scenarios:
                        if (reference["from"] == case["url"] and case["start"] <= reference["start"] < case["end"]
                                and directory.manual(page["url"], self.publishers.get(case["subject"], ""))):
                            from wsc.search.connectors.writers import deployment_condition
                            if condition := deployment_condition(page, case["subject"]):
                                case["deployment"] = condition
            if not all("qualification" in row for row in rows):
                gaps.append("missing_option_conditions")
            if len(evidence.get("writer_limits", [])) != 2 and any(
                    "qualification" in row and not row["qualification"]["topic_matches"] for row in rows):
                gaps.append("option_topic_unverified")
        comparison = {} if self.subjects else compare_statements(self.statements, self.question)
        if (not version and not self.subjects and not self.target and not self.catalogue
                and self.platform in {"web", "supplied"}):
            for page in self.originals.values():
                if note := decision_note(page, self.question):
                    evidence["decision_note"] = note
                    break
        if comparison or (self.probe and not self.subjects):
            evidence["applicability"] = {"followup": self.probe, **comparison}
            if not comparison:
                gaps.append("qualification_unverified")
        if len(self.originals) > 1:
            terms = list(dict.fromkeys(_terms(self.question[:512])))[:32]
            evidence["source_comparison"] = compare_sources(list(self.originals.values()), terms)
            if (not version and not self.target and not self.catalogue and self.platform in {"web", "supplied"}
                    and not self.subjects):
                groups = evidence["source_comparison"]["groups"]
                if link := method_link(list(self.originals.values()), groups, self.question, self.profiles):
                    evidence["method_links"] = [link]
        evidence["identifiers"] = [item for pg in self.originals.values() for item in identifiers(pg)]
        if self.aliases:
            evidence.update(compare_titles(self.aliases, list(self.originals.values())))
        return evidence


# Existing imports keep referring to the same task-local graph.
Observation = EvidenceGraph
