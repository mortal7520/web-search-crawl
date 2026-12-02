"""Uniform JSON envelopes and context-safe body capping."""

from __future__ import annotations

import contextlib
import json
from typing import Any

DEFAULT_MAX_CHARS = 20_000


def cap_text(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, bool]:
    s = str(text or "")
    limit = max(1, int(max_chars))
    if len(s) <= limit:
        return s, False
    return s[:limit] + f"\n\n... [truncated {len(s) - limit} chars]", True


def ok_envelope(data: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    if data:
        out.update(data)
    if extra:
        out.update(extra)
    return out


def err_envelope(error: str | Exception, *, state: str = "error", **extra: Any) -> dict[str, Any]:
    msg = f"{type(error).__name__}: {error}" if isinstance(error, Exception) else str(error)
    out: dict[str, Any] = {"ok": False, "state": state, "error": msg}
    if extra:
        out.update(extra)
    return out


def _fast_dumps(obj: Any, *, indent: int | None = 2) -> str:
    with contextlib.suppress(Exception):
        import orjson

        if indent == 2:
            return orjson.dumps(obj, option=orjson.OPT_INDENT_2).decode("utf-8")
        if indent is None:
            return orjson.dumps(obj).decode("utf-8")
    return json.dumps(obj, ensure_ascii=False, indent=indent)


def dumps_json(obj: Any, *, indent: int | None = 2, max_chars: int | None = None) -> str:
    """Serialize `obj` to valid JSON using Rust `orjson` fast path; shrink cleanly if `max_chars` exceeded."""
    txt = _fast_dumps(obj, indent=indent)
    if max_chars is None or len(txt) <= max_chars:
        return txt

    def _shrink(val: Any, limit: int) -> Any:
        if isinstance(val, str):
            return val[:limit] + f"... [truncated {len(val) - limit} chars]" if len(val) > limit else val
        if isinstance(val, list):
            if len(val) > 20:
                val = val[:20]
            return [_shrink(x, max(120, limit // 2)) for x in val]
        if isinstance(val, dict):
            return {k: _shrink(v, limit) for k, v in val.items()}
        return val

    for str_limit in (2000, 500, 160):
        shrunk = _shrink(obj, str_limit)
        if isinstance(shrunk, dict):
            shrunk["_truncated"] = True
        cand = _fast_dumps(shrunk, indent=indent)
        if len(cand) <= max_chars:
            return cand
    return _fast_dumps({"ok": bool(obj.get("ok")) if isinstance(obj, dict) else False, "_truncated": True}, indent=None)
