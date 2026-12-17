"""The current task's candidate ledger. A model may nominate only existing leads."""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from wsc.search.fusion import candidate_key


@dataclass(slots=True)
class LeadFrontier:
    discovery: dict[str, dict] = field(default_factory=dict)
    reserve: dict[str, dict] = field(default_factory=dict)
    deferred: set[str] = field(default_factory=set)
    seen: set[str] = field(default_factory=set)
    attempted: set[str] = field(default_factory=set)
    suggestions: dict[str, str] = field(default_factory=dict)
    exploring: bool = False
    conditions: tuple[str, ...] = ()

    def new_host(self, pending):
        tried = {urlsplit(u).hostname for u in self.discovery if candidate_key(u) in self.seen}
        if tried:
            return next((u for u in pending if candidate_key(u) not in self.seen
                         and urlsplit(u).hostname not in tried), None)

    def remaining(self) -> list[str]:
        return [u for u in self.discovery if candidate_key(u) not in self.seen and u not in self.deferred]

    def menu(self, limit=24) -> dict[str, str]:
        """Stable ordinal within the task, never a new URL from a model or a page."""
        pending = set(self.remaining())
        menu = {}
        for i, url in enumerate(self.discovery, 1):
            if url in pending:
                menu[f"L{i}"] = url
                if len(menu) >= limit:
                    break
        return menu

    def nominate(self, leads: list[dict], menu: dict[str, str]) -> None:
        self.suggestions.clear()
        for lead in leads:
            url = menu.get(lead["lead_id"])
            if url is not None:
                self.suggestions.setdefault(url, lead["reason"])

    def next_suggestion(self, pending) -> str:
        return next((u for u in self.suggestions if u in pending and candidate_key(u) not in self.seen), "")

    def snapshot(self) -> dict:
        return {"offered": len(self.discovery), "pending": len(self.remaining()),
                "strategy": "explore" if self.exploring else "focus",
                "reserve": len(self.reserve), "deferred": len(self.deferred)}
