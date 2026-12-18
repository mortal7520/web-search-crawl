"""L2 HTML/Markdown distillation, Content-Type dispatch, WAF challenge detection, KaTeX preservation, and Scrapling/Crawl4AI structured extraction."""

from __future__ import annotations

import contextlib
import html as _html
import json
import re
import unicodedata
import urllib.parse
from typing import Any

from wsc.gpu import get_sidecar
from wsc.kernel.config import APP_ROOT, STATE_DIR, find_node, native_sqlite_dir, run_cmd, safe_is_file
from wsc.kernel.models import Page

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
    "text/vtt",
    "application/x-subrip",
    "text/x-component",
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
_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def parse_content_signals(headers: dict[str, str] | None) -> dict[str, Any]:
    """Parse Cloudflare `Content-Signal` and `X-Robots-Tag` headers (most-restrictive-wins)."""
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    sig = hdrs.get("content-signal", "").lower()
    robots = hdrs.get("x-robots-tag", "").lower()
    no_store = any(tok in robots for tok in ("noindex", "noarchive", "noai", "noimageai")) or "ai-input=no" in sig or "use=immediate" in sig
    vary_tokens = {t.strip().lower() for t in hdrs.get("vary", "").split(",") if t.strip()}
    return {
        "content_signal": sig,
        "x_robots_tag": robots,
        "allow_cache": not no_store and "no-store" not in hdrs.get("cache-control", "").lower(),
        "vary_rsc": "rsc" in vary_tokens,
    }


_PRIVATE_GLYPH = re.compile("[\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd]")


def has_visible_text(text: str) -> bool:
    return any(not ch.isspace() and unicodedata.category(ch) not in {"Cc", "Cf"} for ch in text)


def assess_text_quality(page: Page) -> Page:
    """Retain partial evidence but keep corrupted or font-dependent prose out of success paths."""
    if page.error or not 200 <= page.status < 300:
        return page
    text = page.markdown or page.text
    if not has_visible_text(text):
        page.error = "empty_content"
        return page
    # A few decorative icons or a quoted replacement character are normal.
    threshold = max(3, (len(text) + 49) // 50)  # at least 2% of the extracted text
    replacements = text.count("\ufffd")
    issue = page.meta.get("decode_issue")
    # Bad bytes in a discarded script or comment need not damage the article.
    if issue == "invalid_bytes" and text.strip() and not replacements and "\ufffd" not in page.title:
        issue = None
    if issue or replacements >= threshold:
        page.meta.update(text_quality="low", replacement_count=replacements)
        page.error = "low_quality: " + (issue or "replacement_characters")
    elif _PRIVATE_GLYPH.search(text):
        count = sum(1 for _ in _PRIVATE_GLYPH.finditer(text))
        if count >= threshold:
            page.meta.update(text_quality="incomplete", private_use_count=count)
            page.error = "incomplete: private_use_glyphs"
    return page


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


_RSC_T_HEADER_RE = re.compile(rb"^([0-9a-fA-F]+):T([0-9a-fA-F]+),")
_RSC_JSON_LINE_RE = re.compile(r"^[0-9a-f]+:([\[{\"'].*)$", re.I)
_RSC_NOISE_PREFIXES = ("http://", "https://", "/_next/", "static/chunks/", "$L", "$S", "$@", "data:image/")


def parse_rsc_flight(raw: str) -> str:
    """Parse Next.js App Router React Server Components (`RSC: 1`) Flight stream (including multi-line `T<hexlen>,` chunks and CJK text)."""
    if not (raw or "").strip():
        return ""
    chunks: list[str] = []

    def _is_readable_text(s: str) -> bool:
        if not s or s.startswith(_RSC_NOISE_PREFIXES):
            return False
        if _CJK_CHAR_RE.search(s):
            return len(s) >= 8
        return len(s) >= 18 and " " in s

    def _walk(v: Any, depth: int = 0) -> None:
        if depth > 8 or len(chunks) > 200:
            return
        if isinstance(v, str):
            s = re.sub(r"\s+", " ", v).strip()
            if _is_readable_text(s):
                chunks.append(s)
        elif isinstance(v, dict):
            for k, val in v.items():
                if str(k) in {"className", "style", "dangerouslySetInnerHTML", "srcSet"}:
                    continue
                _walk(val, depth + 1)
        elif isinstance(v, list):
            for item in v[:80]:
                _walk(item, depth + 1)

    buf = raw.encode("utf-8", errors="replace")
    pos = 0
    total = len(buf)
    records = 0
    while pos < total and records < 600:
        while pos < total and buf[pos : pos + 1] in (b"\r", b"\n"):
            pos += 1
        if pos >= total:
            break
        records += 1
        mt = _RSC_T_HEADER_RE.match(buf[pos : pos + 48])
        if mt:
            byte_len = int(mt.group(2), 16)
            start = pos + mt.end()
            if start + byte_len > total:
                # Truncated T-record: reject incomplete bytes instead of accepting partial payload as complete
                break
            end = start + byte_len
            txt = buf[start:end].decode("utf-8", errors="replace").strip()
            if _is_readable_text(re.sub(r"\s+", " ", txt)):
                chunks.append(txt)
            pos = end
            continue
        nl = buf.find(b"\n", pos)
        if nl == -1:
            line_b = buf[pos:]
            pos = total
        else:
            line_b = buf[pos:nl]
            pos = nl + 1
        line = line_b.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        if mj := _RSC_JSON_LINE_RE.match(line):
            with contextlib.suppress(ValueError):
                _walk(json.loads(mj.group(1)))
    return "\n\n".join(dict.fromkeys(chunks))[:24000]


def _escape_md_cell(val: str) -> str:
    return val.replace("|", "\\|")


def _parse_span(attr: str | None) -> int:
    try:
        v = int(str(attr or "1").strip())
        return max(1, min(v, 50))
    except (TypeError, ValueError):
        return 1


def extract_tables(html: str) -> list[dict[str, Any]]:
    """Extract HTML `<table>` elements with full `rowspan`/`colspan` grid alignment, explicit header semantics, and GFM Markdown."""
    if not (html or "").strip():
        return []
    out: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        from selectolax.lexbor import LexborHTMLParser

        tree = LexborHTMLParser(html)
        for tbl in tree.css("table")[:30]:
            direct_trs: list[tuple[bool, Any]] = []
            node = tbl.child
            while node is not None:
                if node.tag == "tr":
                    direct_trs.append((False, node))
                elif node.tag in ("thead", "tbody", "tfoot"):
                    in_thead = node.tag == "thead"
                    sub = node.child
                    while sub is not None:
                        if sub.tag == "tr":
                            direct_trs.append((in_thead, sub))
                        sub = sub.next
                node = node.next

            grid: list[list[str | None]] = []
            row_is_header: list[bool] = []
            for r_idx, (in_thead, tr) in enumerate(direct_trs):
                cells: list[Any] = []
                c = tr.child
                while c is not None:
                    if c.tag in ("th", "td"):
                        cells.append(c)
                    c = c.next
                if not cells:
                    continue
                is_hdr = in_thead or all(cell.tag == "th" for cell in cells)
                while len(grid) <= r_idx:
                    grid.append([])
                row_is_header.append(is_hdr)
                col = 0
                for cell in cells:
                    while col < len(grid[r_idx]) and grid[r_idx][col] is not None:
                        col += 1
                    val = re.sub(r"\s+", " ", (cell.text(separator=" ") or "")).strip()
                    attrs = cell.attributes or {}
                    cspan = _parse_span(attrs.get("colspan"))
                    rspan = _parse_span(attrs.get("rowspan"))
                    for dr in range(rspan):
                        rr = r_idx + dr
                        while len(grid) <= rr:
                            grid.append([])
                        while len(grid[rr]) < col + cspan:
                            grid[rr].append(None)
                        for dc in range(cspan):
                            if grid[rr][col + dc] is None:
                                grid[rr][col + dc] = val
                    col += cspan

            norm_rows: list[tuple[bool, list[str]]] = []
            for idx, raw_row in enumerate(grid):
                vals = ["" if v is None else v for v in raw_row]
                if any(vals):
                    is_hdr = row_is_header[idx] if idx < len(row_is_header) else False
                    norm_rows.append((is_hdr, vals))
            if not norm_rows:
                continue
            max_cols = max(len(r[1]) for r in norm_rows)
            if max_cols < 2 and len(norm_rows) < 2:
                continue
            padded = [(h, r + [""] * (max_cols - len(r))) for h, r in norm_rows]
            if padded[0][0]:
                headers = padded[0][1]
                body_rows = [r for _, r in padded[1:]]
            else:
                headers = [f"col_{i + 1}" for i in range(max_cols)]
                body_rows = [r for _, r in padded]
            md_lines = [
                "| " + " | ".join(_escape_md_cell(h) for h in headers) + " |",
                "| " + " | ".join("---" for _ in headers) + " |",
                *("| " + " | ".join(_escape_md_cell(v) for v in row) + " |" for row in body_rows),
            ]
            out.append({"headers": headers, "rows": body_rows, "markdown": "\n".join(md_lines)})
    return out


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


def _label_tab_panels(tree: Any) -> None:
    """Keep each accessible alternative beside its label, without enabling hidden text globally."""
    def blocked(node: Any) -> bool:
        a = node.attributes
        return ("disabled" in a or "inert" in a or "style" in a
                or any((a.get(k) or "").lower() == "true" for k in ("aria-hidden", "aria-disabled")))

    def unavailable(node: Any) -> bool:
        while node and node.parent:
            if ("hidden" in node.attrs or "inert" in node.attrs
                    or (node.attrs.get("aria-hidden") or "").lower() == "true"):
                return True
            node = node.parent
        return False

    for row in tree.css('[role="tablist"]'):
        group = row.parent
        if not group or blocked(row) or blocked(group) or unavailable(row):
            continue
        # Only a self-contained control row followed by panels, optionally in a wrapper.
        children = group.iter()
        if next(children, None) != row:
            continue
        panels = list(children)
        if len(panels) == 1:
            wrapper = panels[0]
            if blocked(wrapper) or "hidden" in wrapper.attrs or wrapper.attrs.get("role"):
                continue
            panels = list(wrapper.iter())
        tabs = list(row.iter())
        if len(tabs) != len(panels) or len(tabs) < 2:
            continue
        # Docusaurus links by position. Otherwise require both directions of the ARIA binding.
        positional = "tabs-container" in (group.attrs.get("class") or "").split()
        labels = []
        ids = set()
        for tab, panel in zip(tabs, panels, strict=True):
            t, p = tab.attributes, panel.attributes
            if (t.get("role") != "tab" or p.get("role") != "tabpanel"
                    or blocked(tab) or blocked(panel) or "hidden" in t or next(tab.iter(), None)):
                break
            if not positional or "aria-controls" in t or "aria-labelledby" in p:
                if (not t.get("id") or not p.get("id")
                        or t.get("aria-controls") != p["id"] or p.get("aria-labelledby") != t["id"]):
                    break
                if t["id"] == p["id"] or t["id"] in ids or p["id"] in ids:
                    break
                ids.update((t["id"], p["id"]))
            if t.get("aria-selected") != ("false" if "hidden" in p else "true"):
                break
            label = tab.text(strip=True)
            if not label or p.get("hidden") not in (None, "", "hidden"):
                break
            labels.append(label)
        if len(labels) != len(tabs) or sum("hidden" not in p.attrs for p in panels) != 1:
            continue
        for label, panel in zip(labels, panels, strict=True):
            marker = tree.create_node("p")
            marker.insert_child(label)
            panel.insert_before(marker)
            if "hidden" in panel.attrs:
                del panel.attrs["hidden"]
        row.decompose()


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
            ab = urllib.parse.urljoin(base_url, _html.unescape(raw.strip()))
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
        if "tablist" in html:
            _label_tab_panels(tree)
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

            ext = trafilatura.extract(cleaned_html, url=base_url or None, output_format="markdown", include_links=True)
            if ext and len(ext.strip()) > len(md):
                md = ext.strip()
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


def _node_text(node: Any) -> str:
    """Extract full descendant text from an element without leaking raw HTML on empty tags."""
    if hasattr(node, "get_all_text"):
        return re.sub(r"\s+", " ", str(node.get_all_text(separator=" ", strip=True) or "")).strip()
    return str(node.get() if hasattr(node, "get") else node or "").strip()


def extract_css(
    html: str,
    *,
    selectors: dict[str, str],
    url: str = "",
    adaptive: bool = False,
    base_selector: str = "",
    drop_empty: bool = False,
) -> dict[str, list[str]] | list[dict[str, str]]:
    """Extract fields via `Scrapling.Selector` (flat dict or row-scoped list via `base_selector`), pinning adaptive SQLite to WAL-safe dir."""
    from scrapling.parser import Selector

    storage_args: dict[str, Any] = {}
    if adaptive:
        db_dir = native_sqlite_dir(STATE_DIR)
        db_dir.mkdir(parents=True, exist_ok=True)
        storage_args = {"storage_file": str(db_dir / "scrapling_adaptive.db")}
    doc = Selector(html, url=url or "https://local.invalid/", adaptive=adaptive, **({"storage_args": storage_args} if storage_args else {}))
    if base_selector.strip():
        base_sel = base_selector.strip()
        row_nodes = doc.css(base_sel, identifier="__base__", adaptive=adaptive, auto_save=adaptive) if adaptive else doc.css(base_sel)
        records: list[dict[str, str]] = []
        for row in row_nodes:
            rec: dict[str, str] = {}
            for field, css in selectors.items():
                nodes = row.css(css)
                vals = [_node_text(n) for n in nodes]
                rec[field] = " ".join(v for v in vals if v)
            if not drop_empty or any(rec.values()):
                records.append(rec)
        return records
    out: dict[str, list[str]] = {}
    for field, css in selectors.items():
        nodes = doc.css(css, identifier=field, adaptive=adaptive, auto_save=adaptive) if adaptive else doc.css(css)
        vals = [_node_text(n) for n in nodes]
        out[field] = [v for v in vals if v]
    return out


def extract_crawl4ai_schema(html: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract structured records using official `Crawl4AI` `JsonCssExtractionStrategy` (Apache-2.0)."""
    from wsc.fetch.crawl_cache import cache_root

    cache_root()
    from crawl4ai.extraction_strategy import JsonCssExtractionStrategy

    strat = JsonCssExtractionStrategy(schema)
    return list(strat.extract(url="", html_content=html))
