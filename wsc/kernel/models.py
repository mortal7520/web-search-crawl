"""L0 canonical typed data models shared across all layers (zero upward imports)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Page:
    url: str
    status: int = 0
    engine: str = "http"
    title: str = ""
    markdown: str = ""
    text: str = ""
    html: str = ""
    links: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    error: str = ""
    body_sha: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 400 and bool((self.markdown or self.text).strip())

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "url": self.url,
            "status": self.status,
            "engine": self.engine,
            "title": self.title,
            "markdown": self.markdown,
            "links": self.links[:100],
            "elapsed_ms": round(self.elapsed_ms, 1),
            "error": self.error,
            "meta": self.meta,
        }
        if self.body_sha:
            out["body_sha"] = self.body_sha
        return out

    def to_read_dict(self) -> dict[str, Any]:
        """Single-page JSON only: bind the exact returned Markdown to its fetch metadata."""
        out = self.to_dict()
        if self.ok() and (self.markdown or "").strip():
            out["evidence"] = {
                "schema_version": 1,
                "url": self.url,
                "status": self.status,
                "engine": self.engine,
                # An optional archive reference, not a hash of the raw HTTP response.
                "body_sha": self.body_sha or None,
                "markdown_sha256": hashlib.sha256(self.markdown.encode("utf-8")).hexdigest(),
            }
        return out


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str = ""
    source: str = ""
    score: float = 0.0
    platform: str = "web"

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "source": self.source,
            "score": round(float(self.score), 6),
            "platform": self.platform,
        }


@dataclass
class DocResult:
    ok: bool
    engine: str
    path: str
    markdown: str = ""
    chars: int = 0
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "engine": self.engine,
            "path": self.path,
            "chars": self.chars or len(self.markdown),
            "markdown": self.markdown,
            "error": self.error,
            "meta": self.meta,
        }


@dataclass
class ShadowRoute:
    host: str
    method: str
    path_template: str
    sample_url: str
    status: int = 200
    content_type: str = "application/json"

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "method": self.method,
            "path_template": self.path_template,
            "sample_url": self.sample_url,
            "status": self.status,
            "content_type": self.content_type,
        }


@dataclass
class WatchDiff:
    url: str
    label: str
    change_status: str
    changed: bool
    old_sha: str
    new_sha: str
    diff_preview: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "label": self.label,
            "change_status": self.change_status,
            "initial": self.change_status == "new",
            "changed": self.changed,
            "old_sha": self.old_sha,
            "new_sha": self.new_sha,
            "diff_preview": self.diff_preview,
        }
