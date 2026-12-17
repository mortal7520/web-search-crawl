"""Declared relationships are leads. They may only reorder existing candidates."""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin, urlsplit

from markdown_it import MarkdownIt
from selectolax.lexbor import LexborHTMLParser

from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.search.fusion import candidate_key

# Explicit references to material take precedence over a preferred display URL.
VERSION_LINKS = ("latest-version", "successor-version")
_ORDER = ("isBasedOn", "codeRepository", "dc.source", "blockquote", "q", "cite-as", *VERSION_LINKS, "canonical")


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
        for name in ("canonical", "cite-as", *VERSION_LINKS):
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
        prior = by_key.setdefault(claim["key"], claim)
        if claim["kind"] in VERSION_LINKS:
            prior.setdefault("version_relation", claim["kind"])
    return list(by_key.values())[:16]


def relative_references(page: dict):
    """Join relative Markdown destinations to extracted links without inventing URLs."""
    url = page["url"]
    links = {s for s in page.get("links", ()) if isinstance(s, str) and 0 < len(s) <= 400}
    text = page["markdown"]
    if not links or (page.get("meta") or {}).get("final_url") != url or "](" not in text:
        return
    sample = text[:96000]
    if len(sample) < len(text):
        sample = sample.rpartition("\n")[0]
    lines = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", sample)), len(sample)]
    parser = MarkdownIt("commonmark")
    for block in parser.parse(sample):
        if block.type != "inline" or not block.map or "](" not in block.content:
            continue
        # Retain the original page offsets even with CRLF and repeated text.
        start, end = (lines[i] for i in block.map)
        if end - start > 720:
            continue
        inside = False
        prose = []
        mentioned = []
        for token in block.children or ():
            if token.type == "link_open":
                inside = True
                href = token.attrGet("href")
                if not href or href.startswith(("#", "//")):
                    continue
                try:
                    if urlsplit(href).scheme:
                        continue
                    resolved = urljoin(url, href)
                except ValueError:
                    continue
                if resolved in links:
                    mentioned.append(resolved)
            elif token.type == "link_close":
                inside = False
            elif not inside and token.type == "text":
                prose.append(token.content)
        if not mentioned or not any(ch.isalnum() for ch in "".join(prose)):
            continue
        excerpt = text[start:end].rstrip("\r\n")
        for dest in mentioned:
            yield candidate_key(dest), {"start": start, "end": start+len(excerpt),
                                        "excerpt": scrub_credentials(excerpt)}


def preferred(origins: dict, pending: dict, seen: set) -> tuple[str, dict] | None:
    """Choose by specificity of a declaration, then by original result order."""
    by_key = {}
    for claim in origins.values():
        key = claim["key"]
        if key not in by_key or _ORDER.index(claim["kind"]) < _ORDER.index(by_key[key]["kind"]):
            by_key[key] = claim
    options = [(u, by_key[k]) for u in pending if (k := candidate_key(u)) not in seen and k in by_key]
    return min(options, key=lambda pair: _ORDER.index(pair[1]["kind"]), default=None)


def trace(origins: dict, discovery: dict, seen: set, landings: dict) -> list[dict]:
    """Join on the requested address. Redirected and unverified landings stay distinct."""
    candidates = {candidate_key(u): u for u in reversed(discovery)}
    rows = []
    for (source, dest), claim in origins.items():
        if dest not in candidates:
            continue
        row = {"from": source, "requested": candidates[dest], "field": claim["field"], "kind": claim["kind"]}
        if claim.get("version_relation") and claim["version_relation"] != claim["kind"]:
            row["version_relation"] = claim["version_relation"]
        page = landings.get(dest)
        if not page:
            row["state"] = "unconfirmed" if dest in seen else "unread"
        else:
            final = page["final"]
            row["to"] = page["url"]
            row["input_url"] = page["input_url"]
            row["state"] = ("unknown_landing" if not final else
                            "matched_url" if candidate_key(final) == dest else "redirected")
        rows.append(row)
    return rows
