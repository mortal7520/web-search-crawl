"""Upgrade #2 — Tier-0 Edge Markdown (`Accept: text/markdown`), Sharded `/_llms/*`, Next.js `RSC: 1` & `Content-Signal`.

Supports:
1. Cloudflare Markdown for Agents (`Accept: text/markdown, text/html;q=0.9`), frontmatter title,
   `x-markdown-tokens` / `x-original-tokens`, and trailing JSON-LD fences.
2. RFC 8288 `Link: <...>; rel="alternate"; type="text/markdown"` & recursive Mintlify `/_llms/*.txt` shard discovery.
3. Next.js 14-16 App Router `RSC: 1` (`Accept: text/x-component`) Flight header builder & `Vary: RSC` detection.
4. Cloudflare `Content-Signal` (`use=immediate|reference|full`) & IETF `Content-Usage` (`draft-ietf-aipref-attach-05`).
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from wsc.contracts import CapsuleManifest, ContentSignals, ContractCase, FetchRequest, parse_content_signals_headers
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="edge_negotiator",
    slot="edge",
    version="3.0.0",
    spdx_license="MIT",
    description="Negotiates edge Markdown, parses Content-Signal/Content-Usage, discovers sharded /_llms/*, and probes Next.js RSC.",
    contracts=(
        ContractCase(
            name="markdown_edge_parse",
            url="https://developers.cloudflare.com/workers/",
            expect_status=200,
            min_chars=30,
        ),
    ),
)

EDGE_ACCEPT_MARKDOWN = (
    "text/markdown, text/x-markdown;q=0.95, text/html;q=0.9, "
    "application/xhtml+xml;q=0.85, image/jxl;q=0.8, image/webp;q=0.8, */*;q=0.7"
)

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)
_FM_TITLE_RE = re.compile(r"(?im)^title:\s*[\"']?(.+?)[\"']?\s*$")
_ALT_MD_LINK_RE = re.compile(
    r"""<([^>]+)>\s*;\s*[^>]*rel=["']?alternate["']?[^>]*type=["']?text/markdown["']?"""
    r"""|<([^>]+)>\s*;\s*[^>]*type=["']?text/markdown["']?[^>]*rel=["']?alternate["']?""",
    re.I,
)
_LLMS_SHARD_RE = re.compile(r"(?:https?://[^\s<>)\"'\]]+/_llms/[^\s<>)\"'\]]+\.(?:txt|md)|/_llms/[A-Za-z0-9._/-]+\.(?:txt|md))")


def parse_content_signals(headers: dict[str, str] | None) -> ContentSignals:
    """Parse Cloudflare `Content-Signal` and IETF `Content-Usage` headers with most-restrictive-wins."""
    return parse_content_signals_headers(headers)


def extract_edge_markdown_payload(body: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Extract clean Markdown, frontmatter title, and token telemetry from a `text/markdown` edge response."""
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    title = ""
    clean_md = (body or "").strip()
    m_fm = _FRONTMATTER_RE.match(clean_md)
    if m_fm:
        fm_block = m_fm.group(1)
        mt = _FM_TITLE_RE.search(fm_block)
        if mt:
            title = mt.group(1).strip()
        clean_md = clean_md[m_fm.end() :].strip()
    if not title:
        mh1 = re.search(r"(?m)^#\s+(.+)$", clean_md)
        if mh1:
            title = mh1.group(1).strip()[:240]

    meta: dict[str, Any] = {"edge_markdown": True}
    for hk, mk in (("x-markdown-tokens", "edge_markdown_tokens"), ("x-original-tokens", "edge_original_tokens")):
        if hdrs.get(hk, "").strip().isdigit():
            meta[mk] = int(hdrs[hk].strip())
    alt_md = discover_alternate_markdown_url(hdrs.get("link", ""), base_url="")
    if alt_md:
        meta["alternate_markdown_link"] = alt_md
    return {"title": title, "markdown": clean_md, "text": clean_md, "meta": meta}


def discover_alternate_markdown_url(link_header: str, base_url: str) -> str:
    """Parse RFC 8288 `Link` header for `rel="alternate"; type="text/markdown"`."""
    if not link_header:
        return ""
    m = _ALT_MD_LINK_RE.search(link_header)
    if not m:
        return ""
    raw = (m.group(1) or m.group(2) or "").strip()
    return urllib.parse.urljoin(base_url, raw) if (raw and base_url) else raw


def extract_llms_txt_links_and_shards(llms_text: str, base_url: str) -> tuple[list[str], list[str]]:
    """Extract both content links and Mintlify `/_llms/*.txt` nested shard index URLs."""
    links: list[str] = []
    shards: list[str] = []
    seen_l: set[str] = set()
    seen_s: set[str] = set()
    for raw in _LLMS_SHARD_RE.findall(llms_text or ""):
        full = urllib.parse.urljoin(base_url, raw.rstrip(".,;:)]}"))
        if full not in seen_s:
            seen_s.add(full)
            shards.append(full)
    for raw in re.findall(r"https?://[^\s<>)\"'\]]+", llms_text or ""):
        u = raw.rstrip(".,;:)]}")
        if u not in seen_s and u not in seen_l:
            seen_l.add(u)
            links.append(u)
    for rel in re.findall(r"\[[^\]]+\]\((/[^)\s]+)\)", llms_text or ""):
        u = urllib.parse.urljoin(base_url, rel)
        if u not in seen_s and u not in seen_l:
            seen_l.add(u)
            links.append(u)
    return links, shards


def supports_nextjs_rsc_flight(headers: dict[str, str] | None, html: str = "") -> bool:
    vary = str((headers or {}).get("vary") or (headers or {}).get("Vary") or "").lower()
    return "rsc" in vary or "next-router-state-tree" in vary or "__next_f.push" in (html or "")[:40000]


def build_rsc_flight_headers(base_headers: dict[str, str] | None = None) -> dict[str, str]:
    out = dict(base_headers or {})
    out.update({
        "RSC": "1",
        "Accept": "text/x-component, */*;q=0.8",
        "Next-Router-State-Tree": "%5B%22%22%2C%7B%7D%5D",
    })
    return out


class EdgeNegotiatorCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST

    @hookimpl
    def wsc_negotiate_edge(self, request: FetchRequest, headers: dict[str, str]) -> dict[str, str]:
        out = dict(headers)
        if request.prefer_markdown_edge and "Accept" not in request.headers and "accept" not in request.headers:
            out["Accept"] = EDGE_ACCEPT_MARKDOWN
        return out


def create_capsule() -> EdgeNegotiatorCapsule:
    return EdgeNegotiatorCapsule()
