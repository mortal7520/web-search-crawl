"""Declared relationships are leads. They may only reorder existing candidates."""
from __future__ import annotations

import json
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser

from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.search.fusion import candidate_key

# Explicit references to material take precedence over a preferred display URL.
_ORDER = ("isBasedOn", "codeRepository", "dc.source", "blockquote", "q", "cite-as", "canonical")


def _json_sources(node):
    text = node.text()
    if len(text) > 65536:
        return
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return
    if not isinstance(data, dict) or data.get("@context") not in (
            "https://schema.org", "https://schema.org/", "http://schema.org", "http://schema.org/"):
        return
    for name in ("isBasedOn", "codeRepository"):
        values = data.get(name)
        for value in (values[:8] if isinstance(values, list) else [values]):
            if isinstance(value, dict):
                value = value.get("url") or value.get("@id")
            if isinstance(value, str):
                yield name, value


def declarations(url: str, html: str) -> list[dict]:
    """No network, remote JSON contexts, implied search terms or unbounded DOM processing."""
    if not html or len(html) > 1_000_000:
        return []
    tree = LexborHTMLParser(html)
    base = tree.css_first("base[href]")
    claims = []

    def add(kind: str, raw: str | None, field: str) -> None:
        if not raw or len(raw) > 1024 or raw.startswith("#") or raw != raw.strip():
            return
        if any(c.isspace() or ord(c) < 32 for c in raw):
            return
        if ((base is not None or kind in ("dc.source", "isBasedOn", "codeRepository"))
                and not raw.lower().startswith(("https://", "http://"))):
            return  # Don't guess the document base.
        try:
            dest, _ = validate_public_url(urljoin(url, raw), resolve_dns=False)
        except ValueError:
            return
        key = candidate_key(dest)
        if scrub_credentials(dest) != dest:
            return
        claims.append({"key": key, "kind": kind, "field": field})

    for n, node in enumerate(tree.css("head link[rel][href]")[:64], 1):
        rel = (node.attributes["rel"] or "").lower().split()
        for name in ("canonical", "cite-as"):
            if name in rel:
                add(name, node.attributes["href"], f"head link[rel][href] #{n}")
    for n, node in enumerate(tree.css("head meta[name][content]")[:96], 1):
        if (node.attributes["name"] or "").lower() == "dc.source":
            add("dc.source", node.attributes["content"], f"head meta[name][content] #{n}")
    for n, node in enumerate(tree.css("blockquote[cite], q[cite]")[:16], 1):
        add(node.tag, node.attributes["cite"], f"{node.tag}[cite] (quote #{n})")
    for n, node in enumerate(tree.css('script[type="application/ld+json"]')[:8], 1):
        for kind, value in _json_sources(node):
            add(kind, value, f"JSON-LD #{n} / {kind}")
    by_key = {}
    canonical = {c["key"] for c in claims if c["kind"] == "canonical"}
    for claim in sorted(claims, key=lambda c: _ORDER.index(c["kind"])):
        if claim["key"] == candidate_key(url) or (claim["kind"] == "canonical" and len(canonical) > 1):
            continue
        by_key.setdefault(claim["key"], claim)
    return list(by_key.values())[:16]


def preferred(origins: dict, pending: dict, seen: set) -> tuple[str, dict] | None:
    """Choose by specificity of a declaration, then by original result order."""
    by_key = {}
    for claim in origins.values():
        key = claim["key"]
        if key not in by_key or _ORDER.index(claim["kind"]) < _ORDER.index(by_key[key]["kind"]):
            by_key[key] = claim
    options = [(u, by_key[k]) for u in pending if (k := candidate_key(u)) not in seen and k in by_key]
    return min(options, key=lambda pair: _ORDER.index(pair[1]["kind"]), default=None)


def trace(origins: dict, discovery: dict, seen: set, destinations: dict) -> list[dict]:
    """Join on the requested address. Redirected and unverified landings stay distinct."""
    candidates = {candidate_key(u): u for u in reversed(discovery)}
    rows = []
    for (source, dest), claim in origins.items():
        if dest not in candidates:
            continue
        row = {"from": source, "requested": candidates[dest], "field": claim["field"], "kind": claim["kind"]}
        page = destinations.get(dest)
        if not page:
            row["state"] = "unconfirmed" if dest in seen else "unread"
        else:
            final = (page.get("meta") or {}).get("final_url")
            row["to"] = page["url"]
            row["state"] = ("unknown_landing" if not final else
                            "matched_url" if candidate_key(final) == dest else "redirected")
        rows.append(row)
    return rows
