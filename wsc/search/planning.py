"""Decision boundary for one research request. No I/O or global task state."""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from wsc.search import directory
from wsc.search.fusion import candidate_key
from wsc.search.observation import Observation
from wsc.search.providers import is_cjk_query, repository_matches
from wsc.search.qualifications import limitation_query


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


@dataclass(frozen=True)
class ResearchPlan:
    task: Observation
    sites: tuple[str, ...]
    limit: int
    rounds: int
    budget: int
    timeout: float
    version: str = ""
    standard_url: str = ""
    sources: tuple[str, ...] = ()
    locator: str = ""
    work: str = ""
    registry: bool = False
    legacy: bool = False
    allow_directory: bool = True

    def decide(self, logs: list[dict], hits: list[dict], fetched: list[dict]) -> Decision:
        """Read the previous outcome, then issue exactly one action or a terminal reason."""
        task = self.task
        q, target, platform = task.question, task.target, task.platform
        count = len(logs)

        def halt(reason):
            return Decision("stop", q, 0, self.sites, stop=reason)

        if count == 0:
            query = f"{target} {q}" if target and target.casefold() not in q.casefold() else q
            if task.focus and not self.legacy and self.budget and not self.version:
                query = task.focus
            query = task.catalogue.get("phrase") or query
            action = ("supplied" if platform == "supplied" else "standard" if self.standard_url else
                      "version" if self.version else "discover")
            return Decision(action, query, self.budget - int(self.registry), self.sites)

        if self.standard_url or self.version:
            return halt("identifier_checked")
        if platform == "supplied":
            return halt("closed_pool")
        if target and task.matches:
            return halt("target_matched")
        if not self.budget or self.limit <= 0:
            return halt("no_read_budget")
        if count >= self.rounds:
            return halt("round_limit")

        cap = max(1, self.budget // 2)
        if count == 1 and task.catalogue.get("records"):
            cap = min(self.budget, cap + self.budget - logs[0]["fetched"])
        if target:
            cap = 1

        def search(action, query, **kwargs):
            if any(log["query"] == query for log in logs):
                if not task.remaining():
                    return halt("no_new_candidates")
                return Decision("remaining", query, cap, self.sites)
            return Decision(action, query, cap, self.sites, **kwargs)

        if target:
            query = logs[-1]["query"]
            if count == 1 and re.fullmatch(r"[\w][\w. ]*", q):
                query = f"{target.rsplit('/', 1)[-1]} in:name" if platform == "github" else f'"{target}"'
            return search("target", query)
        if count == 1 and self.locator and candidate_key(self.locator) not in task.seen:
            return Decision("locator", q, cap, self.sites)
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
        if count == 1 and task.aliases:
            return search("alias", f'"{task.aliases[0]["title"]}"')
        if count == 1 and task.publishers and self.allow_directory and logs[-1]["ok"] and (missing := task.missing_manuals()):
            host = missing[0]
            if directory.paired_indexes(missing) and self.limit >= 2 and self.budget >= 4:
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
        return search("title_context", _derive_followup_query(q, fetched))


def _usable(page: dict[str, Any]) -> bool:
    return (not page.get("error") and 200 <= int(page.get("status") or 0) < 300
            and bool((page.get("markdown") or "").strip())
            and (page.get("meta") or {}).get("text_quality") not in {"low", "incomplete"})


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
