"""Upgrade #6 — Single-Pass Lexbor AST + Hydration-First + Rust `html-to-markdown` Distiller.

Fixes the v2 `to_markdown()` bottleneck where `trafilatura.extract()` was invoked TWICE per page
before ever consulting `hydration.py` or Rust `html-to-markdown`, and where `extract_links()`
re-parsed the entire HTML DOM a third time.
"""

from __future__ import annotations

import contextlib
import re
from typing import Any

from wsc.contracts import CapsuleManifest, ContractCase
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="single_pass_distiller",
    slot="distiller",
    version="3.0.0",
    spdx_license="MIT",
    description="Single-pass Lexbor DOM parse + Hydration-first + KaTeX preservation + Rust html-to-markdown + single fast Trafilatura fallback.",
    optional_deps=("selectolax", "html_to_markdown", "trafilatura"),
    contracts=(
        ContractCase(
            name="single_pass_article_katex",
            url="https://example.com/article",
            expect_status=200,
            min_chars=30,
            max_parse_ms=15.0,
        ),
    ),
)

_PRUNE_TAGS_CSS = (
    "script, style, noscript, svg, template, iframe, nav, header, footer, aside, form, "
    "[role='navigation'], [role='banner'], [role='contentinfo'], [aria-hidden='true']"
)
_NOISE_ATTR_RE = re.compile(
    r"(?:cookie|consent|gdpr|banner|sidebar|breadcrumb|navbar|nav-menu|footer|social-share|newsletter|popup|modal|advert)",
    re.I,
)


def _rewrite_math_nodes(tree: Any) -> int:
    """Convert KaTeX/MathML annotations into LaTeX `$...$` / `$$...$$` once per container."""
    rewritten, seen_ids = 0, set()
    for sel, block in (
        ("span.katex-display, div.katex-display, math[display='block']", True),
        ("span.katex, math, [data-latex], [data-math]", False),
    ):
        for node in list(tree.css(sel)):
            nid = getattr(node, "mem_id", id(node))
            if nid in seen_ids:
                continue
            parent = getattr(node, "parent", None)
            while parent is not None and getattr(parent, "mem_id", id(parent)) not in seen_ids:
                parent = getattr(parent, "parent", None)
            if parent is not None:
                continue
            tex = (node.attributes.get("data-latex") or node.attributes.get("data-math") or "").strip()
            if not tex:
                ann = node.css_first("annotation[encoding*='tex'], annotation")
                tex = (ann.text(deep=True) or "").strip() if ann is not None else ""
            if tex:
                seen_ids.add(nid)
                delim = "$$" if block else "$"
                node.replace_with(f" {delim}{tex}{delim} ")
                rewritten += 1
    return rewritten


def distill_single_pass(
    html: str,
    url: str = "",
    *,
    query: str | None = None,
    extra_chunks: list[Any] | None = None,
    prune: bool = True,
) -> dict[str, Any]:
    """Parse HTML once in C-speed Lexbor, prioritizing structured hydration + Rust html-to-markdown."""
    if not html:
        return {"title": "", "markdown": "", "text": "", "links": [], "meta": {}}

    from crawl.hydration import extract_hydration_markdown
    from crawl.models import _query_bm25_prune_markdown, estimate_boilerplate_ratio, normalize_href_fast, origin_of_base

    title, links, seen_links, seen_raw = "", [], set(), set()
    cleaned_html, tree_plain_text, has_semantic_main, math_count = html, "", False, 0

    h_md, h_txt, h_kind = "", "", ""
    if ("ld+json" in html[:60000] or "__NEXT_DATA__" in html[:80000] or "__next_f.push" in html or extra_chunks):
        with contextlib.suppress(Exception):
            h_md, h_txt, h_kind = extract_hydration_markdown(html, url, extra_chunks=extra_chunks, min_chars=120)

    base_origin = origin_of_base(url)
    with contextlib.suppress(Exception):
        from selectolax.lexbor import LexborHTMLParser

        tree = LexborHTMLParser(html)
        tnode = tree.css_first("title")
        if tnode is not None:
            title = re.sub(r"\s+", " ", (tnode.text(deep=True) or "")).strip()[:300]
        for anode in tree.css("a[href]"):
            href = anode.attributes.get("href") or ""
            if not href or href[0] == "#" or href in seen_raw:
                continue
            seen_raw.add(href)
            norm = normalize_href_fast(href, base_origin, url)
            if norm and norm not in seen_links:
                seen_links.add(norm)
                links.append(norm)

        if prune:
            math_count = _rewrite_math_nodes(tree)
            for node in tree.css(_PRUNE_TAGS_CSS):
                node.decompose()
            for node in list(tree.css("[class], [id]")):
                if node.tag in ("body", "html", "main", "article"):
                    continue
                cls, nid_attr = node.attributes.get("class") or "", node.attributes.get("id") or ""
                if (cls and _NOISE_ATTR_RE.search(cls)) or (nid_attr and _NOISE_ATTR_RE.search(nid_attr)):
                    if len((node.text(deep=True, separator=" ") or "").strip()) < 1200:
                        node.decompose()
            main_node = None
            for sel in ("article", "main", "[role='main']"):
                mains = tree.css(sel)
                if mains:
                    best_len, best = max((len((n.text(deep=True, separator=" ") or "").strip()), n) for n in mains)
                    if best_len >= 80:
                        main_node, cleaned_html, has_semantic_main = best, (best.html or html), True
                        break
            if not has_semantic_main and tree.body and tree.body.html:
                main_node, cleaned_html = tree.body, tree.body.html
            if main_node is not None:
                tree_plain_text = re.sub(r"\s+", " ", (main_node.text(deep=True, separator=" ") or "")).strip()

    md = ""
    txt = ""
    cand = ""
    distill_mode = "rust_lexbor"

    # 3. Primary fast path: Rust `html-to-markdown` on pruned semantic container or clean DOM
    if prune:
        with contextlib.suppress(Exception):
            import html_to_markdown

            res = html_to_markdown.convert(cleaned_html)
            cand = re.sub(r"\n{3,}", "\n\n", str(getattr(res, "content", res) or "")).strip()
            if len(cand) >= 60:
                bp = estimate_boilerplate_ratio(cand, "")
                if has_semantic_main or math_count > 0 or bp <= 0.28:
                    md = cand
                    txt = tree_plain_text or re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cleaned_html)).strip()

    # 4. Hydration promotion when richer or when DOM shell was sparse
    if h_md and (not md or len(md) < 120 or (h_kind in ("jsonld", "next_data", "rsc_flight") and len(h_txt) > len(txt) * 1.15)):
        md, txt, distill_mode = h_md, h_txt, f"hydration:{h_kind}"

    # 5. Single-call fast Trafilatura fallback ONLY when noisy unstructured HTML failed boilerplate gate
    if not md:
        with contextlib.suppress(Exception):
            import trafilatura

            try:
                t_md = trafilatura.extract(
                    html, url=url, output_format="markdown",
                    include_links=True, include_formatting=True, include_tables=True, fast=True,
                ) or ""
            except TypeError:
                t_md = trafilatura.extract(
                    html, url=url, output_format="markdown",
                    include_links=True, include_formatting=True, include_tables=True,
                ) or ""
            if len(t_md) > len(md):
                md = t_md.strip()
                txt = re.sub(r"\s+", " ", re.sub(r"[#*_`>|]", " ", md)).strip()
                distill_mode = "trafilatura_fast_single"

    # 6. Short-snippet preservation: when Trafilatura stripped headings on <80-char fragments, prefer pruned Rust AST
    if len(md) < 80 and cleaned_html:
        if not cand:
            with contextlib.suppress(Exception):
                import html_to_markdown

                res = html_to_markdown.convert(cleaned_html)
                cand = re.sub(r"\n{3,}", "\n\n", str(getattr(res, "content", res) or "")).strip()
        if len(cand) > len(md):
            md = cand
            txt = tree_plain_text or re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cleaned_html)).strip()
            distill_mode = "rust_short_snippet"
    if not txt:
        txt = tree_plain_text or re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cleaned_html)).strip()
    if query and md:
        md = _query_bm25_prune_markdown(md, query)

    return {
        "title": title,
        "markdown": md.strip(),
        "text": txt.strip(),
        "links": links,
        "meta": {"distill_mode": distill_mode, "math_preserved": math_count},
    }


class SinglePassDistillerCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST

    @hookimpl
    def wsc_distill_html(
        self,
        html: str,
        url: str,
        content_type: str,
        query: str | None,
        extra_chunks: list[Any] | None,
    ) -> dict[str, Any]:
        _ = content_type
        return distill_single_pass(html, url, query=query, extra_chunks=extra_chunks)


def create_capsule() -> SinglePassDistillerCapsule:
    return SinglePassDistillerCapsule()
