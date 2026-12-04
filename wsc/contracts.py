"""Pure zero-bloat data contracts & DTOs for WebSearchCrawl v3.0 detachable slots.

Enforced by `tach.toml`: `wsc.contracts` sits at Layer 0 (`depends_on = []`) and imports
ONLY Python stdlib so every capsule can be tested and audited in complete isolation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Literal

SlotState = Literal["ACTIVE", "DETACHED", "DEGRADED", "ERROR"]
RetentionMode = Literal["full", "reference", "immediate", "disallowed"]


@dataclass(frozen=True)
class ContractCase:
    """Scrapy 2.20-inspired declarative offline WARC verification contract."""

    name: str
    url: str
    fixture_warc: str = ""
    expect_status: int = 200
    forbid_markers: tuple[str, ...] = (
        "Verify you are human",
        "cf-browser-verification",
        "<title>Just a moment",
    )
    min_chars: int = 40
    required_fields: tuple[str, ...] = ()
    max_parse_ms: float = 25.0
    expected_sha256: str = ""


@dataclass(frozen=True)
class CapsuleManifest:
    """Self-describing metadata header required on every detachable v3 capsule."""

    id: str
    slot: str
    version: str = "3.0.0"
    spdx_license: str = "MIT"
    description: str = ""
    optional_deps: tuple[str, ...] = ()
    contracts: tuple[ContractCase, ...] = ()


@dataclass
class SlotStatus:
    """Runtime readiness & detachability receipt for doctor/MCP/audit surfaces."""

    id: str
    slot: str
    module: str
    state: SlotState
    enabled: bool
    priority: int = 100
    reason: str = ""
    loc: int = 0
    version: str = "3.0.0"


@dataclass(frozen=True)
class ContentSignals:
    """Parsed Cloudflare `Content-Signal` & IETF `aipref` (`Content-Usage`) directives."""

    search_allowed: bool = True
    ai_input_allowed: bool = True
    ai_train_allowed: bool = True
    retention_mode: RetentionMode = "full"

    @property
    def allow_persistent_storage(self) -> bool:
        return self.ai_input_allowed and self.retention_mode in ("full", "reference")


def parse_content_signals_headers(headers: dict[str, str] | None) -> ContentSignals:
    """Stdlib-only Cloudflare `Content-Signal` & IETF `Content-Usage` parser (most-restrictive wins)."""
    if not headers:
        return ContentSignals()
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    raw_cs, raw_cu = lower.get("content-signal", ""), lower.get("content-usage", "")
    if not raw_cs and not raw_cu:
        return ContentSignals()
    search_ok = ai_input_ok = ai_train_ok = True
    retention: str = "full"
    for part in re.split(r"[,;]", raw_cs):
        if "=" not in part:
            continue
        k, v = (x.strip().lower().strip("\"'") for x in part.split("=", 1))
        if k == "search" and v in ("no", "n", "0", "false"):
            search_ok = False
        elif k in ("ai-input", "ai_input") and v in ("no", "n", "0", "false"):
            ai_input_ok, retention = False, "disallowed"
        elif k in ("ai-train", "ai_train") and v in ("no", "n", "0", "false"):
            ai_train_ok = False
        elif k == "use":
            modes = ("full", "reference", "immediate", "disallowed")
            if v in modes and modes.index(v) > modes.index(retention):
                retention = v
    for part in re.split(r"[,;]", raw_cu):
        if "=" not in part:
            continue
        k, v = (x.strip().lower().strip("\"'?") for x in part.split("=", 1))
        if k in ("train-ai", "train-genai") and v in ("n", "no", "0", "disallow"):
            ai_train_ok = False
        elif k == "ai-use" and v in ("n", "no", "0", "disallow"):
            ai_input_ok, retention = False, "disallowed"
        elif k == "search" and v in ("n", "no", "0", "disallow"):
            search_ok = False
    return ContentSignals(search_allowed=search_ok, ai_input_allowed=ai_input_ok, ai_train_allowed=ai_train_ok, retention_mode=retention)  # type: ignore[arg-type]


@dataclass
class FetchRequest:
    """Immutable-intent fetch envelope passed across Edge -> ShadowAPI -> Transport -> Browser slots."""

    url: str
    engine: str = "auto"
    timeout: float = 30.0
    headers: dict[str, str] = field(default_factory=dict)
    cookies: str | None = None
    proxy: str | None = None
    private: bool = False
    stealth: bool = False
    use_cache: bool = True
    query: str | None = None
    prefer_markdown_edge: bool = True
    prefer_rsc_flight: bool = True


@dataclass
class FetchOutcome:
    """Normalized response DTO emitted by any transport, edge, shadow-API, or browser capsule."""

    url: str
    final_url: str = ""
    status: int = 0
    engine: str = ""
    title: str = ""
    html: str = ""
    markdown: str = ""
    text: str = ""
    raw_bytes: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    links: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    signals: ContentSignals = field(default_factory=ContentSignals)
    error: str = ""
    elapsed_ms: float = 0.0

    def ok(self) -> bool:
        return 200 <= self.status < 400 and not self.error and bool(self.markdown or self.text or self.html or self.raw_bytes)


@dataclass(frozen=True)
class RouteRecipe:
    """Credential-free parameterized XHR/GraphQL/RSC API replay recipe (`Unbrowse` pattern)."""

    domain: str
    path_pattern: str
    method: str
    api_url_template: str
    accept_header: str = "application/json"
    extra_headers: dict[str, str] = field(default_factory=dict)
    graphql_op: str = ""
    persisted_sha256: str = ""
    sample_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowFieldSpec:
    """Single field rule inside a row-scoped declarative extraction AST."""

    name: str
    selector: str
    kind: Literal["text", "attribute", "html", "list"] = "text"
    attribute: str = ""
    source: str = ""  # Optional "+ tr" sibling hop for multi-row records (e.g., HN)
    required: bool = False


@dataclass(frozen=True)
class RowSchemaAST:
    """Row-scoped CSS/XPath extraction AST eliminating global-column zip skew."""

    domain: str
    path_prefix: str
    base_selector: str
    fields: tuple[RowFieldSpec, ...]
    version: int = 1
