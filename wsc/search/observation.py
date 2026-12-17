"""Task-local observations. Only search results can introduce fetch targets."""

from __future__ import annotations

import re
from typing import Any

from wsc.search.fusion import candidate_key, requested_title


def arxiv_version(query: str) -> str:
    """Only an explicit modern version identifies one specific abstract."""
    match = re.fullmatch(r"(?:arxiv:\s*)?([0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}v[1-9][0-9]*)",
                         query, flags=re.I | re.ASCII)
    return match[1].lower() if match else ""


def verify_version(page: dict[str, Any], version: str, url: str) -> bool:
    # Submission history also lists earlier versions. Require the pinned
    # landing and the page's own identifier, not a mention or a link.
    return (page["url"] == url and (page.get("meta") or {}).get("final_url") == url
            and page["title"].startswith(f"[{version}]")
            and bool(re.search(r"(?m)^\s*(?:\*\*)?arXiv:" + re.escape(version) + r"(?:\*\*|\s|$)",
                               page["markdown"][:600])))


class Observation:
    """One research request, no cross-task state, no implicit link traversal."""

    def __init__(self, query: str):
        self.title = requested_title(query)
        self.discovery: dict[str, dict[str, Any]] = {}
        self.targets: set[str] = set()
        self.seen: set[str] = set()
        self.links: dict[str, str] = {}
        self.originals: dict[str, dict[str, Any]] = {}
        self.matches: list[str] = []
        self.covered: set[str] = set()
        self.alternatives: dict[str, list[str]] = {}

    def offer(self, hit: dict[str, Any], query: str, rank: int, turn: int) -> None:
        url = str(hit["url"])
        sources = hit.get("sources") or ([hit["source"]] if hit.get("source") else [])
        self.discovery.setdefault(url, {"query": query, "rank": rank, "round": turn, "sources": sources})
        if hit.get("also_seen_at"):
            self.alternatives[url] = hit["also_seen_at"]
        if self.title and " ".join(str(hit.get("title") or "").split()) == self.title:
            self.targets.add(url)

    def failed(self, url: str) -> None:
        """A matching snippet is not evidence that the other page is broken."""
        for other in self.alternatives.get(url, ()):
            self.discovery.setdefault(other, {**self.discovery[url], "sources": [],
                                              "reason": "matching_snippet", "alternative_to": url})

    def remaining(self) -> list[str]:
        return [u for u in self.discovery if candidate_key(u) not in self.seen]

    def plan(self, fresh: list[str], cap: int) -> list[str]:
        """Protect one exact lead, then a corroborating path, then breadth."""
        pending = dict.fromkeys(u for u in [*fresh, *self.discovery] if candidate_key(u) not in self.seen)
        chosen: list[str] = []
        providers = self.covered.copy()

        def take(url: str, reason: str = "") -> None:
            if len(chosen) >= cap or candidate_key(url) in self.seen:
                return
            self.seen.add(candidate_key(url))
            chosen.append(url)
            providers.update(self.discovery[url]["sources"])
            if reason:
                self.discovery[url]["reason"] = reason

        if not self.matches:
            exact = next((u for u in pending if u in self.targets), None)
            if exact:
                take(exact, "title_candidate")
        linked = next((u for u in pending if candidate_key(u) not in self.seen
                       and candidate_key(u) in self.links), None)
        if linked and len(chosen) < cap:
            take(linked, "linked_candidate")
            self.discovery[linked]["linked_from"] = self.links[candidate_key(linked)]
        # Keep ranking order except for the last slot when earlier reads
        # all come from the same providers. This is a lead, not proof.
        for url in pending:
            if len(chosen) == cap:
                break
            if candidate_key(url) in self.seen:
                continue
            if len(chosen) + 1 == cap and providers:
                alternative = next((u for u in pending if candidate_key(u) not in self.seen
                                    and set(self.discovery[u]["sources"]) - providers), None)
                if alternative and alternative != url:
                    take(alternative, "additional_provider")
                    break
            take(url)
        return chosen

    def observe(self, page: dict[str, Any], version: str = "") -> None:
        """Called only for readable, in-scope pages."""
        url = page["url"]
        key = candidate_key(url)
        self.seen.add(key)
        if key in self.originals:
            return
        self.originals[key] = page
        self.covered.update(self.discovery[page["input_url"]]["sources"])
        if version or (self.title and " ".join((page.get("title") or "").split()) == self.title):
            self.matches.append(url)
        for link in page.get("links") or []:
            if isinstance(link, str):
                self.links.setdefault(candidate_key(link), url)

    def summary(self, version: str, budget: int, rounds: list[dict[str, Any]]) -> dict[str, Any]:
        unread = self.remaining()
        direct, related = [], []
        for page in self.originals.values():
            url = page["url"]
            if url in self.matches:
                direct.append({"url": url, "basis": "verified_version" if version else "title_only"})
            referring = self.links.get(candidate_key(page["input_url"]))
            if referring and referring != url:
                related.append({"from": referring, "to": url, "basis": "page_link"})
        gaps = []
        if version and not direct:
            gaps.append("version_unverified")
        elif self.targets and not direct:
            gaps.append("title_unconfirmed")
        if any(r["pending_sources"] for r in rounds):
            gaps.append("pending_sources")
        if any(not r["ok"] for r in rounds):
            gaps.append("search_failed")
        if not self.originals:
            gaps.append("no_readable_evidence")
        if unread:
            gaps.append("unread_candidates")
        stop = ("no_fetch_budget" if not budget else "version_verified" if version and direct
                else "budget_reached" if unread else "no_more_candidates")
        return {"direct": direct, "related": related, "gaps": gaps, "unread": unread, "stop": stop}
