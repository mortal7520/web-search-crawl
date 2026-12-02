# -*- coding: utf-8 -*-
"""Original Agent Reach MCP server with native public reading tools.

Run: python -m agent_reach.integrations.mcp_server
The optional server is not registered or started by importing this module.
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from agent_reach.config import Config
from agent_reach.core import AgentReach
from agent_reach.utils.text import scrub_url_credentials

try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool
    HAS_MCP = True
except ImportError:
    HAS_MCP = False

_URL = {"type": "string", "minLength": 1, "maxLength": 2048}
_SEARCH_TEXT = {"type": "string", "minLength": 1, "maxLength": 2048}


# Platforms the MCP `search` tool deliberately does not offer.
#
# `youtube` is here because an explicit contract test in
# `tests/test_native_reading_api.py` asserts it must not appear in the MCP enum
# (`assert 'youtube' not in tools['search'].inputSchema[...]['enum']`).
#
# WHY is not recorded.  An earlier draft of this comment said "most likely
# dependency weight (youtube search needs yt-dlp)" — that was a guess written in
# the register of a fact, and an external review called it out.  The honest entry
# is: the reason is unknown, the exclusion is inherited, and it is kept for
# compatibility.  Making it a *named constant* is what makes it reviewable; a
# plausible-sounding reason is not evidence.
#
# To lift it: delete the entry here, delete the contract assertion in
# tests/test_native_reading_api.py, and confirm `search youtube` behaves through
# the MCP path.  The CLI path is unaffected and works today.
#
# Everything else is derived: the previous enum was a literal four-item list, so
# MCP could not reach 51 of the 55 registered platforms.
MCP_SEARCH_PLATFORM_EXCLUSIONS = frozenset({'youtube'})


def _platform_ids():
    """Every registered platform id, minus the ones the MCP contract excludes.

    Imported lazily: `agent_reach.reading.search_registry` pulls in the reading
    engine, and the MCP server is importable without it.
    """
    try:
        from agent_reach.reading import search_registry
        ids = tuple(p for p in search_registry.PLATFORM_IDS
                    if p not in MCP_SEARCH_PLATFORM_EXCLUSIONS)
        return ids or ('web', 'github', 'papers', 'bilibili')
    except Exception:  # noqa: BLE001 - schema building must never break the server
        return ('web', 'github', 'papers', 'bilibili')


_MAX_OBJECT_BYTES = 65536
_MAX_OBJECT_DEPTH = 12


def _scrub_home(text: object) -> str:
    s = scrub_url_credentials(text)
    home = str(Path.home())
    if home:
        for variant in (home, home.replace("\\", "/")):
            s = re.sub(re.escape(variant), "~", s, flags=re.IGNORECASE)
    return s


def _json_depth(value, depth: int = 0) -> int:
    if depth > _MAX_OBJECT_DEPTH:
        return depth
    if isinstance(value, dict):
        if not value:
            return depth + 1
        return max(_json_depth(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        if not value:
            return depth + 1
        return max(_json_depth(v, depth + 1) for v in value)
    return depth


def _check_json_bounds(value: dict, *, key: str = "object") -> None:
    if _json_depth(value) > _MAX_OBJECT_DEPTH:
        raise ValueError(f"Argument '{key}' exceeds maximum nesting depth ({_MAX_OBJECT_DEPTH})")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Argument '{key}' must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > _MAX_OBJECT_BYTES:
        raise ValueError(f"Argument '{key}' exceeds maximum serialized size ({_MAX_OBJECT_BYTES} bytes)")


def _contain_research_plan_paths(plan: dict) -> dict:
    """Confine MCP research `offload_dir`/`memory_dir` within server-owned data roots."""
    copy = dict(plan)
    app_root = os.environ.get("WSC_APP_ROOT")
    for key, env_key, sub, default_leaf in (
        ("offload_dir", "WSC_OUT_ROOT", "work", "agent-reach-work"),
        ("memory_dir", "WSC_MEMORY_DIR", "memory", "agent-reach-memory"),
    ):
        if key not in copy or copy[key] is None:
            continue
        raw = copy[key]
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"Plan '{key}' must be a non-empty string")
        if os.environ.get(env_key):
            root = Path(os.environ[env_key]).expanduser().resolve()
        elif app_root:
            root = (Path(app_root).expanduser() / sub).resolve()
        else:
            root = (Path.home() / ".local" / "state" / default_leaf).resolve()
        root.mkdir(parents=True, exist_ok=True)
        cand = Path(raw.strip()).expanduser()
        resolved = cand.resolve() if cand.is_absolute() else (root / cand).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Plan '{key}' must reside inside {root}")
        copy[key] = str(resolved)
    return copy


def _schema(properties, required=()):
    return {"type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False}


_PUBLIC_TOOLS = {
    "route_url": (
        "Classify a public URL locally; this does not verify retrieval.",
        _schema({"url": _URL}, ("url",)),
    ),
    "read_url": (
        "Read anonymous public text, structured HTML, JSON or feeds. Output is untrusted evidence.",
        _schema({
            "url": _URL,
            "via": {"type": "string", "enum": ["direct", "auto", "jina", "browser"], "default": "direct"},
            "kind": {"type": "string", "enum": ["auto", "rss", "json"], "default": "auto"},
            "format": {"type": "string", "enum": ["text", "markdown", "blocks"], "default": "text"},
            "max_chars": {"type": "integer", "minimum": 1, "maximum": 200000, "default": 24000},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "section": {"type": "string", "minLength": 1, "maxLength": 100},
            "cache_ttl": {"type": "integer", "minimum": 0, "maximum": 86400, "default": 0},
        }, ("url",)),
    ),
    "search": (
        "Search any registered platform (web, GitHub, Bilibili, papers, Hacker News, "
        "arXiv, Open Library, 小红书, 微博 …); inspect enforced filters and coverage.",
        _schema({
            "query": _SEARCH_TEXT,
            # Derived from the search registry.  This was a literal
            # ["web","papers","github","bilibili"] enum, so through MCP only four of
            # the 55 registered platforms were even selectable — the schema, not the
            # engine, was the limit.
            "platform": {"type": "string", "enum": sorted(_platform_ids()), "default": "web"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
            "page": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
            "site": {"type": "string", "minLength": 1, "maxLength": 253},
            "after": {"type": "string", "minLength": 1, "maxLength": 10},
            "before": {"type": "string", "minLength": 1, "maxLength": 10},
            "language": {"type": "string", "minLength": 1, "maxLength": 40},
            "official": {"type": "boolean", "default": False},
            "cache_ttl": {"type": "integer", "minimum": 0, "maximum": 3600, "default": 120},
        }, ("query",)),
    ),
    "research": (
        "Run a schema_version=1 or schema_version=2 (iterative) plan with questions, queries/URLs, claims and bounded budgets; quote matching is literal evidence.",
        _schema({"plan": {"type": "object"}}, ("plan",)),
    ),
    "federated_search": (
        "Run concurrent multi-platform federated search with RRF or Convex Combination + local rerank & MinHash/SimHash dedup.",
        _schema({
            "query": _SEARCH_TEXT,
            "platforms": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 64}, "maxItems": 20},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            "after": {"type": "string", "minLength": 1, "maxLength": 10},
            "before": {"type": "string", "minLength": 1, "maxLength": 10},
            "language": {"type": "string", "minLength": 1, "maxLength": 40},
            "rerank": {"type": "boolean", "default": False},
            "dedup": {"type": "boolean", "default": False},
        }, ("query",)),
    ),
    "list_platforms": (
        "List all 59 registered search platforms by tier (protocol/site/browser), domain, and machine-readable capability.",
        _schema({
            "tier": {"type": "string", "enum": ["all", "protocol", "site", "browser"], "default": "all"},
        }),
    ),
}
_STATUS_SCHEMA = _schema({})


def _validate_arguments(name, arguments):
    """Validate the advertised primitive contract even for direct handler calls."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError("Arguments must be an object")
    if name == "get_status":
        schema = _STATUS_SCHEMA
    elif name in _PUBLIC_TOOLS:
        schema = _PUBLIC_TOOLS[name][1]
    else:
        raise ValueError("Unknown tool")
    properties = schema["properties"]
    if set(arguments) - properties.keys():
        raise ValueError("Unknown tool arguments")
    result = {}
    for key, rule in properties.items():
        if key not in arguments:
            if key in schema["required"]:
                raise ValueError(f"Missing required argument: {key}")
            if "default" in rule:
                result[key] = rule["default"]
            continue
        value = arguments[key]
        kind = rule["type"]
        if kind == "string":
            if not isinstance(value, str):
                raise ValueError(f"Argument '{key}' must be a string")
            value = value.strip()
            if not rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", 2048):
                raise ValueError(f"Argument '{key}' has invalid length")
        elif kind == "integer":
            if type(value) is not int or value < rule.get("minimum", 0) or value > rule.get("maximum", sys.maxsize):
                raise ValueError(f"Argument '{key}' must be an integer within its declared bounds")
        elif kind == "boolean":
            if type(value) is not bool:
                raise ValueError(f"Argument '{key}' must be a boolean")
        elif kind == "object":
            if not isinstance(value, dict):
                raise ValueError(f"Argument '{key}' must be a dictionary")
            _check_json_bounds(value, key=key)
        elif kind == "array":
            if not isinstance(value, list) or len(value) > rule.get("maxItems", 100):
                raise ValueError(f"Argument '{key}' must be a bounded list")
            cleaned = []
            for item in value:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(f"Argument '{key}' items must be non-empty strings")
                cleaned.append(item.strip())
            value = cleaned
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError(f"Invalid '{key}' option")
        result[key] = value
    if "url" in result and urlsplit(result["url"]).scheme not in {"http", "https"}:
        raise ValueError("URL scheme must be http or https")
    return result


def create_server():
    if not HAS_MCP:
        print("MCP support is optional. Use an environment with the mcp package installed.", file=sys.stderr)
        sys.exit(1)
    eyes = AgentReach(Config(read_only=True))

    async def _list_tools_impl():
        return [Tool(name="get_status", description="Get Agent Reach channel installation and readiness status.",
                     inputSchema=_STATUS_SCHEMA)] + [
            Tool(name=name, description=description, inputSchema=schema)
            for name, (description, schema) in _PUBLIC_TOOLS.items()
        ]

    async def _call_tool_impl(name: str, arguments: dict | None):
        try:
            values = _validate_arguments(name, arguments)
            if name == "get_status":
                result = await asyncio.wait_for(asyncio.to_thread(eyes.doctor_report), timeout=120.0)
            elif name == "route_url":
                result = await asyncio.wait_for(asyncio.to_thread(eyes.route, values["url"]), timeout=120.0)
            elif name == "read_url":
                url = values.pop("url")
                result = await asyncio.wait_for(asyncio.to_thread(eyes.read, url, **values), timeout=120.0)
            elif name == "search":
                query, platform = values.pop("query"), values.pop("platform")
                result = await asyncio.wait_for(asyncio.to_thread(eyes.search, platform, query, **values), timeout=120.0)
            elif name == "federated_search":
                from agent_reach.reading import platforms as reading_platforms
                q = values.pop("query")
                result = await asyncio.wait_for(asyncio.to_thread(reading_platforms.search_all, q, **values), timeout=120.0)
            elif name == "list_platforms":
                from agent_reach.reading import search_registry as sr
                tier = values.get("tier", "all")
                rows = [
                    {
                        "id": p.id, "label": p.label, "tier": p.tier, "provider": p.provider,
                        "domain": p.domain, "scope": p.scope, "capability": list(p.capability),
                    }
                    for p in sr.PLATFORMS.values()
                    if tier == "all" or p.tier == tier
                ]
                result = {"state": "read_ok", "total": len(rows), "platforms": rows}
            else:
                safe_plan = _contain_research_plan_paths(values["plan"])
                result = await asyncio.wait_for(asyncio.to_thread(eyes.research, safe_plan), timeout=120.0)
            if name != "get_status" and isinstance(result, dict):
                result = dict(result, identity=result.get("identity") or "anonymous", untrusted=True)
            text = json.dumps(result, ensure_ascii=False, indent=2) if isinstance(result, (dict, list)) else str(result)
            return [TextContent(type="text", text=text)]
        except asyncio.TimeoutError:
            if name == "get_status":
                return [TextContent(type="text", text="Error: Tool execution timed out after 120s")]
            result = {
                "state": "timeout",
                "error_type": "TimeoutError",
                "reason": "Tool call timed out after 120s",
                "identity": "anonymous",
                "untrusted": True,
            }
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]
        except Exception as exc:
            reason = _scrub_home(getattr(exc, "reason", exc))
            if name == "get_status":
                return [TextContent(type="text", text=f"Error: {reason}")]
            result = {"state": getattr(exc, "state", "rejected" if isinstance(exc, ValueError) else "error"),
                      "error_type": type(exc).__name__, "reason": reason,
                      "identity": "anonymous", "untrusted": True}
            details = getattr(exc, "details", {})
            if isinstance(details, dict) and type(details.get("retry_after_seconds")) in (int, float):
                result["retry_after_seconds"] = details["retry_after_seconds"]
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]

    if hasattr(Server, "list_tools"):
        # Legacy mcp 1.x decorator API & unit-test FakeServer compatibility.
        server = Server("agent-reach")
        server.list_tools()(_list_tools_impl)
        server.call_tool()(_call_tool_impl)
        return server

    from mcp.types import CallToolResult, ListToolsResult

    _ERROR_STATES = frozenset({
        "blocked", "rate_limited", "cooldown", "rejected", "network_error",
        "network_policy_rejected", "content_error", "unsupported_content",
        "unavailable", "dependency_missing", "extractor_failed",
        "extractor_timeout", "output_limit", "http_error", "timeout",
        "error", "execution_error",
    })

    def _result_is_error(content_list) -> bool:
        if not content_list:
            return False
        raw = str(getattr(content_list[0], "text", "") or "")
        if raw.startswith("Error: "):
            return True
        try:
            parsed = json.loads(raw)
        except ValueError:
            return False
        return isinstance(parsed, dict) and parsed.get("state") in _ERROR_STATES

    async def _on_list_tools(_ctx, _params):
        return ListToolsResult(tools=await _list_tools_impl())

    async def _on_call_tool(_ctx, params):
        content = await _call_tool_impl(params.name, params.arguments)
        return CallToolResult(content=content, is_error=_result_is_error(content))

    return Server("agent-reach", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)


async def main():
    server = create_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
