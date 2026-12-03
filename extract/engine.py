"""Two-tier /extract engine:
  Tier A: Domain/path cached CSS/RSC selector schemas in SQLite WAL (0 LLM tokens)
          with automatic null-rate / structural drift circuit breaker.
  Tier B: JSON Schema -> llama.cpp GBNF grammar compiler + NuExtract-2.0-2B/8B (MIT).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from core.env import STATE_DIR
from core.sqlite_util import connect_wal
from gpu.llama_sidecar import DEFAULT_EXTRACT_MODEL, LlamaSidecarClient

DEFAULT_EXTRACT_DB = STATE_DIR / "extract_schemas.db"
_EXT_LOCK = threading.RLock()


def _neuro_mod():
    with contextlib.suppress(Exception):
        from wsc.registry import get_registry

        return get_registry().get_capsule_module("neuro_extractor")
    return None


def _ensure_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(db_path) if db_path is not None else Path(os.environ.get("WSC_EXTRACT_DB") or DEFAULT_EXTRACT_DB)
    conn = connect_wal(p)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS domain_schemas (
            domain TEXT NOT NULL,
            path_prefix TEXT NOT NULL,
            selectors_json TEXT NOT NULL,
            fingerprints_json TEXT DEFAULT '{}',
            hits INT DEFAULT 0,
            drift_failures INT DEFAULT 0,
            active INT DEFAULT 1,
            updated_at REAL NOT NULL,
            PRIMARY KEY (domain, path_prefix)
        )"""
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(domain_schemas)").fetchall()}
    if "fingerprints_json" not in cols:
        conn.execute("ALTER TABLE domain_schemas ADD COLUMN fingerprints_json TEXT DEFAULT '{}'")
    return conn


def save_domain_selector_schema(
    *,
    domain: str,
    path_prefix: str,
    selectors: dict[str, str],
    fingerprints: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> None:
    with _EXT_LOCK:
        conn = _ensure_db(db_path)
        conn.execute(
            """INSERT INTO domain_schemas(domain, path_prefix, selectors_json, fingerprints_json, hits, drift_failures, active, updated_at)
               VALUES (?, ?, ?, ?, 0, 0, 1, ?)
               ON CONFLICT(domain, path_prefix) DO UPDATE SET
                   selectors_json=excluded.selectors_json,
                   fingerprints_json=excluded.fingerprints_json,
                   drift_failures=0,
                   active=1,
                   updated_at=excluded.updated_at""",
            (
                domain.lower().strip(),
                path_prefix.strip() or "/",
                json.dumps(selectors, ensure_ascii=False),
                json.dumps(fingerprints or {}, ensure_ascii=False),
                time.time(),
            ),
        )


def _lookup_cached_schema(url: str, db_path: str | Path | None = None) -> tuple[str, str, dict[str, str], dict[str, Any]] | None:
    parsed = urllib.parse.urlsplit(url or "")
    dom = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    if not dom:
        return None
    with _EXT_LOCK:
        conn = _ensure_db(db_path)
        rows = conn.execute(
            """SELECT path_prefix, selectors_json, COALESCE(fingerprints_json, '{}') FROM domain_schemas
               WHERE domain = ? AND active = 1
               ORDER BY LENGTH(path_prefix) DESC""",
            (dom,),
        ).fetchall()
    for pref, sjson, fpjson in rows:
        if path.startswith(pref):
            try:
                sel = json.loads(sjson)
                fps = json.loads(fpjson or "{}")
                if isinstance(sel, dict) and sel:
                    return dom, pref, sel, (fps if isinstance(fps, dict) else {})
            except ValueError:
                continue
    return None


def _extract_with_css(html: str, selectors: dict[str, str]) -> dict[str, Any]:
    from selectolax.lexbor import LexborHTMLParser as HTMLParser

    tree = HTMLParser(html or "")
    data: dict[str, Any] = {}
    for field, sel in selectors.items():
        node = tree.css_first(sel)
        data[field] = node.text(deep=True, separator=" ").strip() if node is not None else None
    return data


def _gbnf_string_literal(val: str) -> str:
    esc = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{esc}"'


def json_schema_to_gbnf(schema: dict[str, Any]) -> str:
    """Compile a JSON Schema subset (object, string, integer, number, boolean, array, enum) into llama.cpp GBNF."""
    rules: list[str] = []
    counter = [0]

    def _emit_type(node: dict[str, Any], name: str) -> str:
        if "enum" in node and isinstance(node["enum"], list) and node["enum"]:
            alts = []
            for item in node["enum"]:
                if isinstance(item, str):
                    alts.append(f'"\\"{item}\\""')
                else:
                    alts.append(_gbnf_string_literal(json.dumps(item)))
            rules.append(f"{name} ::= " + " | ".join(alts))
            return name
        t = str(node.get("type") or "string")
        if t == "string":
            rules.append(f"{name} ::= json-string")
            return name
        if t == "integer":
            rules.append(f"{name} ::= json-int")
            return name
        if t == "number":
            rules.append(f"{name} ::= json-number")
            return name
        if t == "boolean":
            rules.append(f"{name} ::= json-bool")
            return name
        if t == "array":
            counter[0] += 1
            item_rule = _emit_type(node.get("items") or {"type": "string"}, f"item-{counter[0]}")
            rules.append(f'{name} ::= "[" ws ({item_rule} ("," ws {item_rule})*)? "]" ws')
            return name
        if t == "object":
            props = node.get("properties") or {}
            if not props:
                rules.append(f'{name} ::= "{{" ws "}}" ws')
                return name
            parts = []
            for idx, (k, sub) in enumerate(props.items()):
                counter[0] += 1
                sub_rule = _emit_type(sub if isinstance(sub, dict) else {"type": "string"}, f"prop-{counter[0]}")
                safe_k = k.replace("\\", "\\\\").replace('"', '\\"')
                kv = f'"\\"{safe_k}\\"" ws ":" ws {sub_rule}'
                if idx > 0:
                    kv = '"," ws ' + kv
                parts.append(kv)
            rules.append(f'{name} ::= "{{" ws ' + " ".join(parts) + ' "}" ws')
            return name
        rules.append(f"{name} ::= json-string")
        return name

    _emit_type(schema or {"type": "object"}, "root")
    primitives = [
        'ws ::= [ \\t\\n]*',
        'json-string ::= "\\"" ([^"\\\\\\x7F\\x00-\\x1F] | "\\\\" (["\\\\bfnrt] | "u" [0-9a-fA-F]{4}))* "\\"" ws',
        'json-int ::= ("-"? ([0-9] | [1-9] [0-9]*)) ws',
        'json-number ::= ("-"? ([0-9] | [1-9] [0-9]*) ("." [0-9]+)? ([eE] [-+]? [0-9]+)?) ws',
        'json-bool ::= ("true" | "false" | "null") ws',
    ]
    return "\n".join(rules + primitives) + "\n"


def extract_structured(
    html: str,
    *,
    url: str = "",
    schema: dict[str, Any] | None = None,
    selectors: dict[str, str] | None = None,
    db_path: str | Path | None = None,
    drift_null_threshold: float = 0.65,
    llama_url: str | None = None,
    model_id: str = DEFAULT_EXTRACT_MODEL,
) -> dict[str, Any]:
    """Run v3 three-stage /extract:
    1. Row-AST (`baseSelector`) or cached CSS selectors
    2. WAF-guarded drift breaker + 0-token Scrapling structural relocation (`<5ms`)
    3. GBNF llama.cpp fallback + automatic Tier-B -> Tier-A CSS selector synthesis writeback!
    """
    from crawl.models import looks_challenged

    ne_mod = _neuro_mod()
    if ne_mod is not None and schema and ("baseSelector" in schema or "base_selector" in schema):
        ast = ne_mod.parse_row_spec_dict(schema, url=url)
        rows = ne_mod.extract_rows_ast(html, ast, base_url=url)
        return {
            "ok": len(rows) > 0,
            "tier": "row_ast",
            "llm_tokens": 0,
            "drift_detected": False,
            "rows": rows,
            "data": {"rows": rows},
        }

    # Guard against WAF challenge poisoning: never invalidate cached selectors on a 403/Turnstile page!
    if html and looks_challenged(200, html, ""):
        return {
            "ok": False,
            "tier": "waf_challenge_blocked",
            "llm_tokens": 0,
            "drift_detected": False,
            "error": "challenge_page_detected_preserving_cached_schema",
            "data": {},
        }

    cached = _lookup_cached_schema(url, db_path) if not selectors else None
    active_selectors = selectors or (cached[2] if cached else None)
    cached_fps = cached[3] if cached else {}
    drift_detected = False

    if active_selectors:
        data = _extract_with_css(html, active_selectors)
        total = max(1, len(active_selectors))
        nulls = sum(1 for v in data.values() if v is None or v == "")
        null_rate = nulls / total
        if null_rate < drift_null_threshold:
            if cached:
                with _EXT_LOCK:
                    conn = _ensure_db(db_path)
                    if not cached_fps and ne_mod is not None:
                        new_fps = ne_mod.fingerprint_selectors(html, active_selectors)
                        conn.execute(
                            "UPDATE domain_schemas SET hits = hits + 1, fingerprints_json = ?, updated_at = ? WHERE domain = ? AND path_prefix = ?",
                            (json.dumps(new_fps, ensure_ascii=False), time.time(), cached[0], cached[1]),
                        )
                    else:
                        conn.execute(
                            "UPDATE domain_schemas SET hits = hits + 1, updated_at = ? WHERE domain = ? AND path_prefix = ?",
                            (time.time(), cached[0], cached[1]),
                        )
            return {
                "ok": True,
                "tier": "css_cache" if cached else "css_explicit",
                "llm_tokens": 0,
                "drift_detected": False,
                "null_rate": round(null_rate, 3),
                "data": data,
            }

        # Stage 2: Zero-token structural fingerprint relocation (<5ms) before invalidating cache!
        if ne_mod is not None and cached and cached_fps:
            healed_sel, healed_data = ne_mod.relocate_drifted_selectors(html, cached_fps)
            merged = {**data, **healed_data}
            healed_nulls = sum(1 for v in merged.values() if v is None or v == "")
            if (healed_nulls / total) < drift_null_threshold and healed_sel:
                updated_sel = {**active_selectors, **healed_sel}
                save_domain_selector_schema(
                    domain=cached[0],
                    path_prefix=cached[1],
                    selectors=updated_sel,
                    fingerprints=ne_mod.fingerprint_selectors(html, updated_sel),
                    db_path=db_path,
                )
                return {
                    "ok": True,
                    "tier": "scrapling_zero_token_relocated",
                    "llm_tokens": 0,
                    "drift_detected": True,
                    "self_healed": True,
                    "data": merged,
                }

        # High null rate -> structural drift detected! Invalidate cached selector
        drift_detected = True
        if cached:
            with _EXT_LOCK:
                conn = _ensure_db(db_path)
                conn.execute(
                    "UPDATE domain_schemas SET drift_failures = drift_failures + 1, active = 0, updated_at = ? WHERE domain = ? AND path_prefix = ?",
                    (time.time(), cached[0], cached[1]),
                )

    # Stage 3: GBNF-constrained decoding via local llama.cpp sidecar + automatic Tier-B -> Tier-A CSS writeback!
    gbnf = json_schema_to_gbnf(schema or {"type": "object"})
    eff_url = llama_url or os.environ.get("WSC_LLAMA_URL")
    if eff_url:
        try:
            from crawl.models import fast_html_to_markdown

            clean_text = fast_html_to_markdown(html)[:8000]
            client = LlamaSidecarClient(base_url=eff_url, timeout=45.0)
            prompt = (
                "Extract the requested JSON object verbatim from the document below. "
                "Use null when a field is missing.\n\n"
                f"Schema: {json.dumps(schema or {}, ensure_ascii=False)}\n\n"
                f"Document:\n{clean_text}\n"
            )
            raw_json = client.chat_gbnf(prompt, grammar=gbnf, model=model_id)
            parsed = json.loads(raw_json)
            auto_cached = False
            if ne_mod is not None and url and isinstance(parsed, dict) and parsed:
                induced = ne_mod.synthesize_selectors_from_extracted(html, parsed)
                if induced:
                    up = urllib.parse.urlsplit(url)
                    dom = (up.hostname or "").lower()
                    pref = "/" + ((up.path or "/").strip("/").split("/")[0] if (up.path or "").strip("/") else "")
                    if dom:
                        save_domain_selector_schema(
                            domain=dom,
                            path_prefix=pref,
                            selectors=induced,
                            fingerprints=ne_mod.fingerprint_selectors(html, induced),
                            db_path=db_path,
                        )
                        auto_cached = True
            return {
                "ok": True,
                "tier": "gbnf_llama",
                "model": model_id,
                "drift_detected": drift_detected,
                "auto_cached_selectors": auto_cached,
                "gbnf_grammar": gbnf,
                "data": parsed,
            }
        except Exception as exc:
            return {
                "ok": False,
                "tier": "gbnf_llama_failed",
                "drift_detected": drift_detected,
                "gbnf_grammar": gbnf,
                "error": f"{type(exc).__name__}: {exc}",
                "data": {},
            }

    return {
        "ok": False,
        "tier": "drift_needs_llm" if drift_detected else "no_schema_or_llama",
        "drift_detected": drift_detected,
        "gbnf_grammar": gbnf,
        "llm_tokens": 0,
        "data": {},
    }
