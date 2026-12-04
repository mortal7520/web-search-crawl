"""Versioned adapter schema and operations abstraction for Agent Reach providers.

Strictly validates arguments against declared schemas and dispatches exclusively
to caller-supplied local callable handlers. Preserves typed exceptions from handlers.
Does not run shell commands, download remote manifests, or perform package installation.
"""

import datetime as dt
import math
import re
from typing import Any, Callable, Dict, Optional

SCHEMA_VERSION = 1


class ProviderError(Exception):
    """Structured error matching platform failure convention."""

    def __init__(self, state: str, reason: str, **details: Any):
        super().__init__(f"{state}: {reason}")
        self.state = state
        self.reason = reason
        self.details = details

    def to_dict(self) -> Dict[str, Any]:
        return {"state": self.state, "reason": self.reason, **self.details}


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_valid_date(value: str) -> bool:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        dt.date.fromisoformat(value)
        return True
    except ValueError:
        return False


# Unified search arguments across all search providers (filtering handled locally by platforms)
_UNIFIED_SEARCH_ARGS = {
    "query": {"type": "str", "required": True, "max_length": 2000, "description": "Search query text"},
    "site": {"type": "str", "required": False, "max_length": 255, "description": "Domain restriction"},
    "after": {"type": "str", "required": False, "format": "YYYY-MM-DD", "description": "Start date bound"},
    "before": {"type": "str", "required": False, "format": "YYYY-MM-DD", "description": "End date bound"},
    "language": {
        "type": "str",
        "required": False,
        "max_length": 40,
        "description": "Language filter tag (for GitHub: primary repo programming language; for others: natural language tag)",
    },
    "official": {"type": "bool", "required": False, "default": False, "constraint": "Requires explicit site if True"},
    "limit": {"type": "int", "required": False, "default": 5, "min": 1, "max": 50},
    "page": {"type": "int", "required": False, "default": 1, "min": 1, "max": 100},
    "cache_ttl": {"type": "int", "required": False, "default": 0, "min": 0, "max": 86400},
    "timeout": {"type": "float", "required": False, "description": "Timeout in seconds"},
    "remaining_seconds": {"type": "float", "required": False, "description": "Remaining budget deadline"},
}

_UNIFIED_SEARCH_OUTPUT = {
    "envelope": "search_result",
    "fields": ["state", "platform", "data", "page", "limit", "returned", "filters", "source"],
}

PROVIDERS_SPEC: Dict[str, Dict[str, Any]] = {
    "exa": {
        "operations": ["search"],
        "description": "Web search via Exa MCP keyless or configured service",
        "capabilities": [
            "web_search",
            "domain_filter",
            "date_bounds",
            "language_filter",
            "site_constrained_official",
        ],
        "auth_scope": "mcporter:exa",
        "deadline_semantics": "Inherits caller monotonic budget, bounded default 30s",
        "arguments": dict(_UNIFIED_SEARCH_ARGS),
        "output_descriptor": dict(_UNIFIED_SEARCH_OUTPUT),
    },
    "github": {
        "operations": ["search"],
        "description": "Repository search via GitHub Search REST API",
        "capabilities": [
            "repository_search",
            "creation_date_filter",
            "language_filter",
            "site_filter",
        ],
        "auth_scope": "none (anonymous only)",
        "deadline_semantics": "Inherits caller monotonic budget, bounded default 30s",
        "arguments": dict(_UNIFIED_SEARCH_ARGS),
        "output_descriptor": dict(_UNIFIED_SEARCH_OUTPUT),
    },
    "crossref": {
        "operations": ["search"],
        "description": "Academic literature search via Crossref REST API",
        "capabilities": [
            "paper_search",
            "publication_interval_filter",
            "doi_landing",
            "site_filter",
            "language_filter",
        ],
        "auth_scope": "none",
        "deadline_semantics": "Inherits caller monotonic budget, bounded default 30s",
        "arguments": dict(_UNIFIED_SEARCH_ARGS),
        "output_descriptor": dict(_UNIFIED_SEARCH_OUTPUT),
    },
    "bilibili": {
        "operations": ["search"],
        "description": "Public video search via Bilibili Web API",
        "capabilities": [
            "video_search",
            "bvid_metadata",
            "date_filter",
            "language_filter",
            "site_filter",
        ],
        "auth_scope": "none",
        "deadline_semantics": "Inherits caller monotonic budget, bounded default 30s",
        "arguments": dict(_UNIFIED_SEARCH_ARGS),
        "output_descriptor": dict(_UNIFIED_SEARCH_OUTPUT),
    },
    "yt-dlp": {
        "operations": ["video"],
        "description": "Public video metadata and timed subtitle extraction via yt-dlp",
        "capabilities": [
            "metadata_extraction",
            "timed_cues",
            "subtitles_language_selection",
        ],
        "auth_scope": "none (anonymous only)",
        "deadline_semantics": "Tightened by caller monotonic deadline, bounded 55s metadata / 75s subtitles max",
        "arguments": {
            "url": {"type": "str", "required": True, "max_length": 2048, "description": "Public video URL"},
            "subtitles": {"type": "bool", "required": False, "default": False, "description": "Whether to fetch subtitles"},
            "language": {"type": "str", "required": False, "default": "en", "max_length": 40, "description": "Subtitle language code"},
            "max_chars": {"type": "int", "required": False, "default": 24000, "min": 1, "max": 200000},
            "offset": {"type": "int", "required": False, "default": 0, "min": 0},
            "timeout": {"type": "float", "required": False, "description": "Timeout in seconds"},
            "remaining_seconds": {"type": "float", "required": False, "description": "Remaining budget deadline"},
        },
        "output_descriptor": {
            "envelope": "video_result",
            "fields": ["state", "data", "text", "total_chars", "next_offset"],
        },
    },
    "direct": {
        "operations": ["read"],
        "description": "Direct HTTP public web content retrieval and clean article extraction",
        "capabilities": [
            "article_body_extraction",
            "encoding_detection",
            "metadata_extraction",
            "cache_support",
            "markdown_format",
            "blocks_format",
            "section_read",
        ],
        "auth_scope": "none",
        "deadline_semantics": "Inherits caller monotonic budget, bounded default 30s",
        "arguments": {
            "url": {"type": "str", "required": True, "max_length": 2048, "description": "Public HTTP/HTTPS URL"},
            "via": {"type": "str", "required": False, "choices": ["direct"], "default": "direct"},
            "kind": {"type": "str", "required": False, "choices": ["auto", "rss", "json"], "default": "auto"},
            "format": {"type": "str", "required": False, "choices": ["text", "markdown", "blocks"], "default": "text"},
            "section": {"type": "str", "required": False, "max_length": 100, "description": "Target section ID"},
            "max_chars": {"type": "int", "required": False, "default": 24000, "min": 1, "max": 200000},
            "offset": {"type": "int", "required": False, "default": 0, "min": 0},
            "cache_ttl": {"type": "int", "required": False, "default": 0, "min": 0, "max": 86400},
            "timeout": {"type": "float", "required": False, "description": "Timeout in seconds"},
            "remaining_seconds": {"type": "float", "required": False, "description": "Remaining budget deadline"},
        },
        "output_descriptor": {
            "envelope": "read_result",
            "fields": ["state", "url", "text", "title", "published", "author", "canonical_url", "links", "extraction"],
        },
    },
    "jina": {
        "operations": ["read"],
        "description": "Public reader fallback via r.jina.ai proxy",
        "capabilities": [
            "markdown_proxy_extraction",
            "cache_support",
        ],
        "auth_scope": "none",
        "deadline_semantics": "Inherits caller monotonic budget, bounded default 30s",
        "arguments": {
            "url": {"type": "str", "required": True, "max_length": 2048, "description": "Public HTTP/HTTPS URL"},
            "via": {"type": "str", "required": False, "choices": ["jina"], "default": "jina"},
            "kind": {"type": "str", "required": False, "choices": ["auto"], "default": "auto"},
            "format": {"type": "str", "required": False, "choices": ["text", "markdown"], "default": "text"},
            "section": {"type": "str", "required": False, "max_length": 100, "description": "Target section ID"},
            "max_chars": {"type": "int", "required": False, "default": 24000, "min": 1, "max": 200000},
            "offset": {"type": "int", "required": False, "default": 0, "min": 0},
            "cache_ttl": {"type": "int", "required": False, "default": 0, "min": 0, "max": 86400},
            "timeout": {"type": "float", "required": False, "description": "Timeout in seconds"},
            "remaining_seconds": {"type": "float", "required": False, "description": "Remaining budget deadline"},
        },
        "output_descriptor": {
            "envelope": "read_result",
            "fields": ["state", "url", "text", "title", "source"],
        },
    },
}


# --- derived search providers -------------------------------------------------
# SearxNG-style "one registry, many backends" pattern: the platform table in
# search_registry.py is the single source of truth for *which* public search
# providers exist.  Declaring them a second time here is how a provider ends up
# registered in one place and missing from the other.
try:
    from . import platform_catalog as _platform_catalog
except ImportError:  # pragma: no cover - circular-import guard for odd loaders
    _platform_catalog = None

if _platform_catalog is not None:
    for _name, _spec in _platform_catalog.provider_specs(_UNIFIED_SEARCH_ARGS, _UNIFIED_SEARCH_OUTPUT).items():
        PROVIDERS_SPEC.setdefault(_name, _spec)


def describe(provider: Optional[str] = None) -> Dict[str, Any]:
    """Return versioned provider capability metadata.

    Readiness note: Declared adapter capabilities decouple schema registration from runtime
    execution readiness or extraction outcome; valid execution requires explicitly supplied local callable handlers.
    """
    if provider is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "readiness": "registered",
            "providers": PROVIDERS_SPEC,
            "readiness_note": "Declared provider presence reflects adapter schema registration only; execution readiness requires explicitly supplied local callable handlers and does not guarantee extraction success.",
        }

    if provider not in PROVIDERS_SPEC:
        raise ProviderError("rejected", f"Unknown provider: '{provider}'")

    return {
        "schema_version": SCHEMA_VERSION,
        "provider": provider,
        "readiness": "registered",
        **PROVIDERS_SPEC[provider],
    }


def validate_args(provider: str, operation: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Strictly validate arguments against declared provider schema.

    Rejects unknown arguments, validates types, bounds, finite numbers, and date formats.
    """
    if not isinstance(args, dict):
        raise ProviderError('rejected', 'Provider arguments must be a JSON object')
    if provider not in PROVIDERS_SPEC:
        raise ProviderError("rejected", f"Unknown provider: '{provider}'")

    spec = PROVIDERS_SPEC[provider]
    if operation not in spec["operations"]:
        raise ProviderError("rejected", f"Provider '{provider}' does not support operation '{operation}'")

    allowed_args = spec["arguments"]
    extra_args = set(args.keys()) - set(allowed_args.keys())
    if extra_args:
        raise ProviderError(
            "rejected",
            f"Unknown argument(s) for {provider}.{operation}: {sorted(extra_args)}",
            allowed=sorted(allowed_args.keys()),
        )

    validated: Dict[str, Any] = {}

    for name, schema in allowed_args.items():
        if name in args:
            val = args[name]
            expected_type = schema["type"]

            # Type and bounds checking
            if expected_type == "str":
                if not isinstance(val, str):
                    raise ProviderError("rejected", f"Argument '{name}' must be a string, got {type(val).__name__}")
                max_len = schema.get("max_length", 2048)
                if len(val) > max_len:
                    raise ProviderError("rejected", f"Argument '{name}' length ({len(val)}) exceeds maximum {max_len}")
                if schema.get("format") == "YYYY-MM-DD" and val is not None:
                    if not _is_valid_date(val):
                        raise ProviderError("rejected", f"Argument '{name}' must be formatted as YYYY-MM-DD, got '{val}'")
                if "choices" in schema and val not in schema["choices"]:
                    raise ProviderError("rejected", f"Argument '{name}' must be one of {schema['choices']}, got '{val}'")
            elif expected_type == "int":
                if not isinstance(val, int) or isinstance(val, bool):
                    raise ProviderError("rejected", f"Argument '{name}' must be an integer, got {type(val).__name__}")
                if "min" in schema and val < schema["min"]:
                    raise ProviderError("rejected", f"Argument '{name}' minimum value is {schema['min']}, got {val}")
                if "max" in schema and val > schema["max"]:
                    raise ProviderError("rejected", f"Argument '{name}' maximum value is {schema['max']}, got {val}")
            elif expected_type == "bool":
                if not isinstance(val, bool):
                    raise ProviderError("rejected", f"Argument '{name}' must be a boolean, got {type(val).__name__}")
            elif expected_type == "float":
                if not isinstance(val, (int, float)) or isinstance(val, bool) or val > 180 or not math.isfinite(val):
                    raise ProviderError("rejected", f"Argument '{name}' must be a finite numeric value, got {val}")
                val = float(val)
                if val <= 0:
                    raise ProviderError("rejected", f"Argument '{name}' must be positive, got {val}")

            validated[name] = val
        elif schema.get("required"):
            raise ProviderError("rejected", f"Missing required argument: '{name}' for {provider}.{operation}")
        elif "default" in schema:
            validated[name] = schema["default"]

    # Semantic cross-argument constraints for search operations
    if operation == "search":
        if validated.get("official") and not validated.get("site"):
            raise ProviderError("rejected", "--official requires an explicit --site domain restriction")
        if validated.get("after") and validated.get("before") and validated["after"] > validated["before"]:
            raise ProviderError("rejected", "--after must not follow --before")

    return validated


def execute(
    provider: str,
    operation: str,
    args: Dict[str, Any],
    handlers: Optional[Dict[Any, Callable[..., Any]]] = None,
) -> Any:
    """Execute provider operation via explicitly provided local callable handlers.

    Preserves typed exception state, reason, and details from underlying handlers.
    Does not execute shell commands or load external unverified code.
    Strictly dispatches only to (provider, operation) or 'provider.operation' handlers.
    """
    validated = validate_args(provider, operation, args)

    if handlers is None or not isinstance(handlers, dict):
        raise ProviderError("rejected", f"No handlers dictionary provided to execute '{provider}.{operation}'")

    handler = handlers.get((provider, operation)) or handlers.get(f"{provider}.{operation}")

    if handler is None or not callable(handler):
        raise ProviderError(
            "rejected",
            f"No callable handler provided for '{provider}.{operation}'",
            registered_handlers=[str(k) for k in handlers.keys()],
        )

    try:
        return handler(**validated)
    except ProviderError:
        raise
    except Exception as exc:
        # Preserve typed failure states (e.g. Failure with state, reason, details)
        if hasattr(exc, "state") and hasattr(exc, "reason"):
            details = getattr(exc, "details", {})
            raise ProviderError(exc.state, exc.reason, **details) from exc
        raise ProviderError("execution_error", f"Handler for '{provider}.{operation}' failed: {exc}") from exc
