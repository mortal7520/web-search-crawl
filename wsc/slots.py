"""Pluggy 1.7.0 hook specifications defining the 9 detachable capability slots.

Note: All hookspec methods explicitly declare `self` per `pluggy >= 1.7.0` (#632)
so zero deprecation warnings are emitted.
"""

from __future__ import annotations

from typing import Any
import pluggy

from .contracts import (
    CapsuleManifest,
    FetchOutcome,
    FetchRequest,
    RowSchemaAST,
)

PROJECT_NAME = "wsc"
hookspec = pluggy.HookspecMarker(PROJECT_NAME)
hookimpl = pluggy.HookimplMarker(PROJECT_NAME)


class WscSlotSpecs:
    """Microkernel capability slot contracts."""

    @hookspec
    def wsc_manifest(self) -> CapsuleManifest:
        """Return the capsule's declarative manifest and offline WARC contracts."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_build_headers(self, request: FetchRequest, tls_major: int) -> dict[str, str] | None:
        """Build major-version coherent User-Agent + Sec-CH-UA* + Accept negotiation headers."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_negotiate_edge(self, request: FetchRequest, headers: dict[str, str]) -> dict[str, str] | None:
        """Inject Tier-0 Edge Markdown (`Accept: text/markdown`) & RSC Flight headers."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_replay_shadow_api(self, request: FetchRequest) -> FetchOutcome | None:
        """Attempt <100ms pure-HTTP replay of a previously learned XHR/GraphQL/RSC API route."""
        raise NotImplementedError

    @hookspec
    def wsc_learn_shadow_api(self, page_url: str, exchanges: list[dict[str, Any]]) -> int:
        """Persist credential-scrubbed XHR/GraphQL/RSC API recipes observed during browser render."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_fetch_transport(self, request: FetchRequest, headers: dict[str, str]) -> FetchOutcome | None:
        """Execute pooled HTTP/2 or HTTP/3 TLS-impersonated fetch with SSRF IP-pinning."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_distill_html(
        self,
        html: str,
        url: str,
        content_type: str,
        query: str | None,
        extra_chunks: list[Any] | None,
    ) -> dict[str, Any] | None:
        """Single-pass HTML -> (title, markdown, text, links, meta) distillation."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_render_browser(self, request: FetchRequest) -> FetchOutcome | None:
        """Render JS-gated page via async multi-context CDP pool + event-driven settle + WebMCP."""
        raise NotImplementedError

    @hookspec(firstresult=True)
    def wsc_extract_structured(
        self,
        html: str,
        url: str,
        schema: dict[str, Any] | None,
        row_ast: RowSchemaAST | None,
    ) -> dict[str, Any] | None:
        """Execute neuro-symbolic row-scoped extraction with zero-token Scrapling drift self-healing."""
        raise NotImplementedError
