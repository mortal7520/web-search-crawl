"""L2 HTML/Markdown distillation, Content-Type dispatch, WAF challenge detection, KaTeX preservation, and Scrapling/Crawl4AI structured extraction."""

from __future__ import annotations

import contextlib
import json
import re
import urllib.parse
from typing import Any

from wsc.gpu import get_sidecar
from wsc.kernel.config import APP_ROOT, STATE_DIR, find_node, run_cmd, safe_is_file

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HREF_RE = re.compile(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\'#][^"\']*)["\']', re.I)
_NEXT_DATA_RE = re.compile(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)
_FM_TITLE_RE = re.compile(r"(?im)^title:\s*[\"']?(.+?)[\"']?\s*$")
_ALT_MD_LINK_RE = re.compile(
    r'<([^>]+)>\s*;\s*[^>]*rel=["\']?alternate["\']?[^>]*type=["\']?text/markdown["\']?'
    r'|<([^>]+)>\s*;\s*[^>]*type=["\']?text/markdown["\']?[^>]*rel=["\']?alternate["\']?',
    re.I,
)
_WAF_SHELL_PATTERNS = (
    "just a moment...",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "challenges.cloudflare.com/turnstile",
    "ddos-guard",
    "access denied | cloudflare",
    "verify you are human",
)
_PASSTHROUGH_CTYPES = (
    "text/plain",
    "application/json",
    "application/ld+json",
    "application/xml",
    "text/xml",
    "application/rss+xml",
    "application/atom+xml",
    "text/csv",
    "application/yaml",
    "text/yaml",
)


def parse_content_signals(headers: dict[str, str] | None) -> dict[str, Any]:
    """Parse Cloudflare `Content-Signal` and `X-Robots-Tag` headers (most-restrictive-wins)."""
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    sig = hdrs.get("content-signal", "").lower()
    robots = hdrs.get("x-robots-tag", "").lower()
    no_store = any(tok in robots for tok in ("noindex", "noarchive", "noai", "noimageai")) or "ai-input=no" in sig or "use=immediate" in sig
    return {
        "content_signal": sig,
        "x_robots_tag": robots,
        "allow_cache": not no_store and "no-store" not in hdrs.get("cache-control", "").lower(),
        "vary_rsc": "rsc" in hdrs.get("vary", "").lower(),
    }


def is_waf_challenge_shell(status: int, html: str, markdown: str) -> bool:
    """Detect short anti-bot / Cloudflare challenge shells that masquerade as HTTP 200 or 403/503."""
    if status in (403, 429, 503):
        return True
    md = (markdown or "").strip()
    if len(md) > 1500:
        return False
    low = ((html or "")[:6000] + "\n" + md[:1500]).lower()
    return any(p in low for p in _WAF_SHELL_PATTERNS)


def parse_edge_markdown(body: str) -> tuple[str, str]:
    clean = (body or "").strip()
    title = ""
    if m := _FRONTMATTER_RE.match(clean):
        if mt := _FM_TITLE_RE.search(m.group(1)):
            title = mt.group(1).strip()
        clean = clean[m.end() :].strip()
    if not title:
        if mh := re.search(r"(?m)^#\s+(.+)$", clean):
            title = mh.group(1).strip()
    return title, clean


def find_alternate_markdown_url(link_hdr: str, base_url: str) -> str:
    """Resolve RFC 8288 alternate `text/markdown` link strictly on exact `(scheme, netloc)` without HTTPS->HTTP downgrade."""
    if not link_hdr:
        return ""
    m = _ALT_MD_LINK_RE.search(link_hdr)
    if not m:
        return ""
    href = (m.group(1) or m.group(2) or "").strip()
    cand = urllib.parse.urljoin(base_url, href)
    sp_base = urllib.parse.urlsplit(base_url)
    sp_cand = urllib.parse.urlsplit(cand)
    if sp_cand.scheme.lower() != sp_base.scheme.lower():
        return ""
    if sp_cand.netloc.lower() != sp_base.netloc.lower():
        return ""
    return cand


def _extract_next_data_text(html: str) -> str:
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        return ""
    try:
        obj = json.loads(m.group(1))
        props = (obj.get("props") or {}).get("pageProps") if isinstance(obj, dict) else None
        if not props:
            return ""
        chunks: list[str] = []

        def _walk(v: Any, depth: int = 0) -> None:
            if depth > 6 or len(chunks) > 80:
                return
            if isinstance(v, str) and len(v.strip()) >= 25 and not v.strip().startswith(("http://", "https://")):
                chunks.append(v.strip())
            elif isinstance(v, dict):
                for val in v.values():
                    _walk(val, depth + 1)
            elif isinstance(v, list):
                for val in v[:40]:
                    _walk(val, depth + 1)

        _walk(props)
        return "\n\n".join(dict.fromkeys(chunks))[:16000]
    except Exception:
        return ""


def extract_defuddle(html: str) -> str:
    """Clean HTML via `defuddle` Node CLI directly (never via `.cmd` shell shim)."""
    node = find_node()
    cli_js = APP_ROOT / "node-tools" / "node_modules" / "defuddle" / "dist" / "cli.js"
    if not node or not safe_is_file(cli_js) or not (html or "").strip():
        return ""
    try:
        rc, out_b, _ = run_cmd([str(node), str(cli_js), "parse", "--md", "-"], stdin_bytes=html.encode("utf-8"), timeout=20.0)
        return out_b.decode("utf-8", errors="replace").strip() if rc == 0 else ""
    except Exception:
        return ""


def html_to_md(html: str, base_url: str = "", *, use_gpu_clean: bool = False) -> tuple[str, str, list[str]]:
    """Distill HTML to Markdown via `selectolax` (KaTeX preserved) + Rust `html-to-markdown` + `trafilatura` + Firecrawl 2-pass + `__NEXT_DATA__` + optional RTX GPU clean."""
    if not (html or "").strip():
        return "", "", []
    m = _TITLE_RE.search(html)
    title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    links: list[str] = []
    if base_url:
        seen: set[str] = set()
        for raw in _HREF_RE.findall(html)[:300]:
            ab = urllib.parse.urljoin(base_url, raw.strip())
            if ab.startswith(("http://", "https://")) and ab not in seen:
                seen.add(ab)
                links.append(ab)

    cleaned_html = html
    with contextlib.suppress(Exception):
        from selectolax.lexbor import LexborHTMLParser

        tree = LexborHTMLParser(html)
        for katex in tree.css(".katex-display, .katex"):
            ann = katex.css_first('annotation[encoding="application/x-tex"]')
            if ann and (tex := (ann.text() or "").strip()):
                is_disp = "katex-display" in (katex.attributes.get("class") or "")
                katex.replace_with(f"$$\n{tex}\n$$" if is_disp else f"${tex}$")
        for tag in ("script", "style", "noscript", "svg", "nav", "footer"):
            for node in tree.css(tag):
                node.decompose()
        if tree.body and tree.body.html:
            cleaned_html = tree.body.html

    md = ""
    with contextlib.suppress(Exception):
        import html_to_markdown

        res = html_to_markdown.convert(cleaned_html)
        md = str(getattr(res, "content", res) or "").strip()
    if len(md) < 120:
        with contextlib.suppress(Exception):
            import trafilatura

            ext = trafilatura.extract(html, url=base_url or None, output_format="markdown", include_links=True)
            if ext and len(ext.strip()) > len(md):
                md = ext.strip()
    if len(md) < 120:
        with contextlib.suppress(Exception):
            import html_to_markdown

            raw_res = html_to_markdown.convert(html)
            raw_md = str(getattr(raw_res, "content", raw_res) or "").strip()
            if len(raw_md) > len(md):
                md = raw_md
    if len(md) < 120:
        if hyd := _extract_next_data_text(html):
            if len(hyd) > len(md):
                md = hyd
    if use_gpu_clean and len(cleaned_html) > 400 and len(md) < 200:
        with contextlib.suppress(Exception):
            if sc := get_sidecar("clean", timeout=35.0):
                gpu_md = sc.clean_html_markdown(cleaned_html)
                if gpu_md and len(gpu_md) > len(md):
                    md = gpu_md
    return title, md, links


def distill_response(body: str, *, content_type: str, base_url: str = "", use_gpu_clean: bool = False) -> tuple[str, str, list[str], bool]:
    """Dispatch distillation by `Content-Type` so `text/plain`, `application/json`, XML, and `llms.txt` are NEVER mangled by HTML parsers."""
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype == "text/markdown":
        title, clean = parse_edge_markdown(body)
        return title, clean, [], True
    if any(ctype == p or ctype.endswith("+json") or ctype.endswith("+xml") for p in _PASSTHROUGH_CTYPES):
        clean = (body or "").strip()
        title = ""
        if ctype == "text/plain" and (mh := re.search(r"(?m)^#\s+(.+)$", clean)):
            title = mh.group(1).strip()
        return title, clean, [], False
    title, md, links = html_to_md(body, base_url, use_gpu_clean=use_gpu_clean)
    return title, md, links, False


def extract_css(html: str, *, selectors: dict[str, str], url: str = "", adaptive: bool = False) -> dict[str, list[str]]:
    """Extract fields via `Scrapling.Selector` with adaptive SQLite persistence pinned under `STATE_DIR` (never pollutes CWD)."""
    from scrapling.parser import Selector

    storage_args: dict[str, Any] = {}
    if adaptive:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        storage_args = {"storage_file": str(STATE_DIR / "scrapling_adaptive.db")}
    doc = Selector(html, url=url or "https://local.invalid/", adaptive=adaptive, **({"storage_args": storage_args} if storage_args else {}))
    out: dict[str, list[str]] = {}
    for field, css in selectors.items():
        nodes = doc.css(css, identifier=field, adaptive=adaptive, auto_save=adaptive) if adaptive else doc.css(css)
        vals = [str(getattr(n, "text", "") or n.get() or "").strip() for n in nodes]
        out[field] = [v for v in vals if v]
    return out


def extract_crawl4ai_schema(html: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract structured records using official `Crawl4AI` `JsonCssExtractionStrategy` (Apache-2.0)."""
    from crawl4ai.extraction_strategy import JsonCssExtractionStrategy

    strat = JsonCssExtractionStrategy(schema)
    return list(strat.extract(url="", html_content=html))
