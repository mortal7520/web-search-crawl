"""Core data models, Rust-backed HTML->Markdown conversion, CSS/JSON-LD extraction, and challenge detection."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass, field

_BOILERPLATE_SELECTORS = (
    "script, style, noscript, svg, template, iframe, nav, header, footer, aside, form, "
    "[role='navigation'], [role='banner'], [role='contentinfo'], [aria-hidden='true']"
)
_BOILERPLATE_ATTR_RE = re.compile(
    r"(?:cookie|consent|gdpr|banner|sidebar|breadcrumb|navbar|nav-menu|footer|social-share|newsletter|popup|modal|advert)",
    re.I,
)

UA_DEFAULT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

JS_MARKERS = re.compile(
    r"(enable\s+javascript|需要开启\s*javascript|__NEXT_DATA__|window\.__NUXT__|"
    r"ng-version=|data-reactroot|id=\"root\"\s*>\s*</div>|id=\"app\"\s*>\s*</div>)",
    re.I,
)

CHALLENGE_TITLE_RE = re.compile(
    r"(just a moment|attention required|checking your browser|verify you are human|"
    r"security verification|access denied|ddos-guard|请完成.*验证|安全验证|访问受限)",
    re.I,
)
CHALLENGE_BODY_RE = re.compile(
    r"(cf-browser-verification|cf-turnstile|/cdn-cgi/challenge-platform/|"
    r"challenges\.cloudflare\.com|checking if the site connection is secure|"
    r"please verify you are a human|g-recaptcha|h-captcha|ray id:\s*[a-f0-9]+)",
    re.I,
)


def parse_cookies(raw: str | None) -> list[dict]:
    """'k=v; k2=v2' -> [{'name': ..., 'value': ...}]."""
    if not raw:
        return []
    out = []
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip():
            out.append({"name": k.strip(), "value": v.strip(), "domain": "", "path": "/"})
    return out


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "ignore")).hexdigest()[:16]


def origin_of_base(url: str) -> str:
    if not url:
        return ""
    bp = urllib.parse.urlsplit(url)
    return f"{bp.scheme.lower()}://{bp.netloc.lower()}" if (bp.scheme.lower() in ("http", "https") and bp.hostname) else ""


def normalize_href_fast(href: str, base_origin: str, base_url: str) -> str:
    """Fast-path href normalization (avoids full urljoin+urlsplit on absolute/root-relative links)."""
    h = (href or "").strip()
    if not h or h[0] == "#":
        return ""
    frag = h.find("#")
    if frag != -1:
        h = h[:frag]
        if not h:
            return ""
    if "@" not in h and " " not in h:
        if base_origin and h[0] == "/" and (len(h) == 1 or h[1] != "/"):
            return base_origin + h
        if h.startswith(("https://", "http://")):
            sep = h.find("://")
            slash = h.find("/", sep + 3)
            qmark = h.find("?", sep + 3)
            if slash == -1 and qmark == -1:
                return h.lower() + "/"
            if slash != -1 and (qmark == -1 or slash < qmark):
                return h[:slash].lower() + h[slash:]
    return normalize_url(h, base_url)


def normalize_url(u: str, base: str | None = None) -> str:
    try:
        if base:
            u = urllib.parse.urljoin(base, u)
        p = urllib.parse.urlsplit(str(u or "").strip())
        if p.scheme.lower() not in ("http", "https") or not p.hostname:
            return ""
        if p.username is not None or p.password is not None:
            return ""
        # Accessing port also checks its syntax and numeric range.
        _ = p.port
    except ValueError:
        return ""
    path = p.path or "/"
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, p.query, ""))


def domain_of(u: str) -> str:
    try:
        return urllib.parse.urlsplit(u).netloc.lower()
    except Exception:
        return ""


def slug(u: str, n: int = 60) -> str:
    p = urllib.parse.urlsplit(u)
    s = (p.netloc + p.path).strip("/")
    s = re.sub(r"[^A-Za-z0-9._/-]+", "_", s)
    s = s.replace("/", "_")[:n].strip("_")
    return s or "index"


def html_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()[:300]


@dataclass
class Page:
    url: str
    status: int = 0
    engine: str = ""
    title: str = ""
    markdown: str = ""
    html: str = ""
    text: str = ""
    links: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    error: str = ""
    elapsed: float = 0.0

    @property
    def content_signals(self):
        from wsc.contracts import ContentSignals

        meta = self.meta.get("content_signals") or {}
        return ContentSignals(
            ai_input_allowed=meta.get("ai_input_allowed", meta.get("allow_persistent_storage", True)),
            ai_train_allowed=meta.get("ai_train_allowed", True),
            search_allowed=meta.get("search_allowed", True),
            retention_mode=meta.get("retention_mode", "full"),
        )

    def record_content_signals(self, headers: dict[str, str] | None) -> None:
        from wsc.contracts import parse_content_signals_headers

        signals = parse_content_signals_headers(headers)
        self.meta["content_signals"] = {
            "allow_persistent_storage": signals.allow_persistent_storage,
            "ai_input_allowed": signals.ai_input_allowed,
            "ai_train_allowed": signals.ai_train_allowed,
            "search_allowed": signals.search_allowed,
            "retention_mode": signals.retention_mode,
        }

    def ok(self) -> bool:
        return (
            200 <= self.status < 400
            and not self.error
            and bool(self.markdown or self.text or self.html)
        )

    def brief(self) -> dict:
        return {
            "url": self.url,
            "status": self.status,
            "engine": self.engine,
            "title": self.title,
            "chars": len(self.markdown or self.text or self.html),
            "links": len(self.links),
            "elapsed": round(self.elapsed, 2),
            "error": self.error,
        }


def _prune_boilerplate_html(html: str) -> str:
    """Strip nav/header/footer/aside/cookie boilerplate via selectolax, preferring <main>/<article> if dense."""
    if not html:
        return ""
    with contextlib.suppress(Exception):
        from selectolax.lexbor import LexborHTMLParser as HTMLParser

        tree = HTMLParser(html)
        for node in tree.css(_BOILERPLATE_SELECTORS):
            node.decompose()
        for node in list(tree.css("[class], [id]")):
            cls_id = f"{node.attributes.get('class', '')} {node.attributes.get('id', '')}".strip()
            if cls_id and _BOILERPLATE_ATTR_RE.search(cls_id):
                # Avoid deleting root/article wrappers accidentally
                if node.tag not in ("body", "html", "main", "article"):
                    txt_len = len((node.text(deep=True, separator=" ") or "").strip())
                    if txt_len < 1200:
                        node.decompose()
        for sel in ("article", "main", "[role='main']"):
            mains = tree.css(sel)
            if mains:
                best = max(mains, key=lambda n: len((n.text(deep=True, separator=" ") or "").strip()))
                if len((best.text(deep=True, separator=" ") or "").strip()) >= 80:
                    return best.html or html
        if tree.body and tree.body.html:
            return tree.body.html
    return re.sub(
        r"(?is)<(script|style|noscript|svg|template|nav|header|footer|aside)\b[^>]*>.*?</\1>",
        "",
        html,
    )


def _query_bm25_prune_markdown(md: str, query: str, *, min_keep_chars: int = 320) -> str:
    """Keep matching paragraphs and their headings, filling short results in document order."""
    s = (md or "").strip()
    q = (query or "").strip()
    if not s or not q or len(s) <= 1200:
        return s
    blocks = [b.strip() for b in re.split(r"\n{2,}", s) if b.strip()]
    if len(blocks) <= 4:
        return s

    def terms(text: str) -> list[str]:
        lower = text.lower()
        words = re.findall(r"[a-z0-9_]{2,}", lower)
        if lower.isascii():
            return words
        chars = re.findall(r"[\u4e00-\u9fff]", lower)
        return words + ([a + b for a, b in zip(chars, chars[1:])] if len(chars) > 1 else chars)

    query_terms = set(terms(q))
    if not query_terms:
        return s

    # BM25 scores were used only to distinguish matches from zero scores.
    # Every match survives, and zero-score ties retain their document order.
    keep = [False] * len(blocks)
    keep[0] = True
    heading = None
    for i, block in enumerate(blocks):
        if block.startswith("#"):
            heading = i
        if not query_terms.isdisjoint(terms(block)):
            keep[i] = True
            if heading is not None:
                keep[heading] = True

    needed = min_keep_chars - sum(len(b) for b, selected in zip(blocks, keep) if selected)
    for i, block in enumerate(blocks):
        if needed <= 0:
            break
        if not keep[i]:
            keep[i] = True
            needed -= len(block)
    return "\n\n".join(b for b, selected in zip(blocks, keep) if selected)


def strip_markdown_for_eval(md: str) -> str:
    """Strip markdown formatting syntax for deterministic 4-gram F1 evaluation."""
    s = str(md or "")
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r" \1 ", s)
    s = re.sub(r"\[([^\]]+)\]\((?:<[^>]+>|[^)]+)\)", r" \1 ", s)
    s = re.sub(r"```[^\n]*\n", "\n", s)
    s = s.replace("```", " ")
    s = re.sub(r"(?m)^\s{0,3}(?:#{1,6}|[-*+]|>|\d+\.)\s+", "", s)
    s = re.sub(r"[|`*_~]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _shingles(text: str, n: int = 4) -> set[tuple[str, ...]]:
    low = strip_markdown_for_eval(text).lower()
    words = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", low)
    if not words:
        return set()
    if len(words) < n:
        return {tuple(words)}
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def compute_shingle_f1(pred_md: str, gold_text: str, *, n: int = 4) -> dict[str, float]:
    """Compute precision, recall, and F1 over word/CJK 4-gram shingles (boilerplate-sensitive)."""
    p_set = _shingles(pred_md, n=n)
    g_set = _shingles(gold_text, n=n)
    if not p_set and not g_set:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "boilerplate_ratio": 0.0}
    if not p_set or not g_set:
        return {"precision": 0.0, "recall": 0.0, "f1": 0.0, "boilerplate_ratio": 1.0 if p_set else 0.0}
    tp = len(p_set & g_set)
    prec = tp / len(p_set)
    rec = tp / len(g_set)
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return {
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "boilerplate_ratio": round(1.0 - prec, 4),
    }


def estimate_boilerplate_ratio(md: str, raw_html_text: str) -> float:
    """Rough online boilerplate heuristic measuring link/nav clutter density inside extracted markdown."""
    if not md:
        return 0.0
    link_chars = sum(len(m.group(0)) for m in re.finditer(r"\[[^\]]+\]\([^)]+\)", md))
    nav_hits = len(re.findall(r"(?im)^(?:home|about|privacy|terms|cookie|sign in|login|subscribe|menu|首页|登录|关于我们|隐私)$", md.strip()))
    base = max(1, len(md))
    ratio = min(1.0, (link_chars * 0.55 / base) + (nav_hits * 0.08))
    return round(ratio, 4)


def fast_html_to_markdown(html: str, *, prune: bool = True) -> str:
    """Prune boilerplate with C-speed selectolax then convert via Rust html-to-markdown."""
    if not html:
        return ""
    cleaned = _prune_boilerplate_html(html) if prune else html
    with contextlib.suppress(Exception):
        from html_to_markdown import convert

        res = convert(cleaned)
        cand = str(getattr(res, "content", res) or "")
        if cand.strip():
            return re.sub(r"\n{3,}", "\n\n", cand).strip()
    try:
        from markdownify import markdownify as _md

        return re.sub(r"\n{3,}", "\n\n", _md(cleaned, heading_style="ATX")).strip()
    except Exception:
        return re.sub(r"<[^>]+>", " ", cleaned).strip()


def to_markdown_with_links(
    html: str,
    url: str,
    *,
    query: str | None = None,
    prune: bool = True,
) -> tuple[str, str, list[str]]:
    """Single-pass html -> (markdown, plain_text, links) without re-parsing DOM for links."""
    if not html:
        return "", "", []
    with contextlib.suppress(Exception):
        from wsc.registry import get_registry

        distiller = get_registry().get_capsule_module("single_pass_distiller")
        if distiller is not None:
            res = distiller.distill_single_pass(html, url, query=query, prune=prune)
            if res.get("markdown") or res.get("text"):
                return (
                    str(res.get("markdown") or ""),
                    str(res.get("text") or ""),
                    list(res.get("links") or []),
                )
    md, txt = to_markdown(html, url, query=query, prune=prune)
    return md, txt, extract_links(html, url)


def to_markdown(
    html: str,
    url: str,
    *,
    query: str | None = None,
    prune: bool = True,
) -> tuple[str, str]:
    """html -> (markdown, plain_text): v3 single-pass Lexbor + Hydration + Rust html-to-markdown -> single fast Trafilatura."""
    if not html:
        return "", ""
    with contextlib.suppress(Exception):
        from wsc.registry import get_registry

        distiller = get_registry().get_capsule_module("single_pass_distiller")
        if distiller is not None:
            res = distiller.distill_single_pass(html, url, query=query, prune=prune)
            if res.get("markdown") or res.get("text"):
                return str(res.get("markdown") or ""), str(res.get("text") or "")

    md = ""
    txt = ""
    with contextlib.suppress(Exception):
        import trafilatura

        md = (
            trafilatura.extract(
                html,
                url=url,
                output_format="markdown",
                include_links=True,
                include_formatting=True,
                include_tables=True,
                fast=True,
            )
            or ""
        )
        txt = re.sub(r"\s+", " ", strip_markdown_for_eval(md)).strip()

    if len(md) < 120:
        with contextlib.suppress(Exception):
            from crawl.hydration import extract_hydration_markdown

            h_md, h_txt, _h_kind = extract_hydration_markdown(html, url, min_chars=100)
            if len(h_md) > len(md):
                md = h_md
                if len(h_txt) > len(txt):
                    txt = h_txt

    if len(md) < 120:
        cleaned_html = _prune_boilerplate_html(html) if prune else html
        with contextlib.suppress(Exception):
            import html_to_markdown

            res = html_to_markdown.convert(cleaned_html)
            cand = str(getattr(res, "content", res) or "")
            cand = re.sub(r"\n{3,}", "\n\n", cand).strip()
            if cand and len(cand) > len(md):
                md = cand

    if len(md) < 80:
        cleaned_html = _prune_boilerplate_html(html) if prune else html
        with contextlib.suppress(Exception):
            from markdownify import markdownify as mdfy

            cand = mdfy(cleaned_html, heading_style="ATX", strip=["script", "style", "noscript"])
            cand = re.sub(r"\n{3,}", "\n\n", cand).strip()
            if cand and len(cand) > len(md):
                md = cand

    if query and md:
        md = _query_bm25_prune_markdown(md, query)

    if not txt:
        cleaned = _prune_boilerplate_html(html) if prune else html
        txt = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", cleaned))
        txt = re.sub(r"\s+", " ", txt).strip()
    return md.strip(), txt.strip()


def extract_links(html: str, base: str) -> list[str]:
    if not html:
        return []
    out, seen = [], set()
    with contextlib.suppress(Exception):
        from selectolax.lexbor import LexborHTMLParser as HTMLParser

        tree = HTMLParser(html)
        for node in tree.css("a[href]"):
            href = node.attributes.get("href") or ""
            if not href or href.startswith("#"):
                continue
            u = normalize_url(href, base)
            if u and u not in seen:
                seen.add(u)
                out.append(u)
        return out
    for m in re.finditer(r"""<a\b[^>]*?href\s*=\s*["']([^"']+)["']""", html, re.I):
        href = m.group(1)
        if href.startswith("#"):
            continue
        u = normalize_url(href, base)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def looks_js_only(html: str, text: str) -> bool:
    if not html:
        return False
    if len(text) < 200 and len(html) > 2000:
        return True
    return bool(JS_MARKERS.search(html[:25000]) and len(text) < 600)


def looks_challenged(status: int, html: str, text: str = "") -> bool:
    """Detect Cloudflare/Turnstile/Captcha/WAF challenge pages (including fake-200 shells)."""
    if status in (403, 429, 503) and (not text or len(text) < 1500):
        return True
    if not html:
        return False
    title = html_title(html)
    body_len = len(text.strip())
    if CHALLENGE_TITLE_RE.search(title) and body_len < 1500:
        return True
    if CHALLENGE_BODY_RE.search(html[:30000]) and body_len < 1500:
        return True
    return False


def parse_css_spec(spec: str) -> dict[str, str]:
    out = {}
    for part in re.split(r"[;,]\s*", spec):
        if not part.strip() or "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def extract_css(html: str, spec: dict[str, str], base: str) -> list[dict]:
    if "__row__" in spec or "_row" in spec:
        ne_mod = None
        with contextlib.suppress(Exception):
            from wsc.registry import get_registry

            ne_mod = get_registry().get_capsule_module("neuro_extractor")
        if ne_mod is not None:
            row_sel = spec.get("__row__") or spec.get("_row") or "tr"
            from wsc.contracts import RowFieldSpec, RowSchemaAST

            fields = []
            for name, raw_sel in spec.items():
                if name in ("__row__", "_row"):
                    continue
                src = ""
                sel = raw_sel
                if sel.startswith("+ tr "):
                    src = "+ tr"
                    sel = sel[5:].strip()
                attr = ""
                kind = "text"
                if "@" in sel:
                    sel, attr = sel.rsplit("@", 1)
                    kind = "attribute"
                fields.append(RowFieldSpec(name=name, selector=sel, kind=kind, attribute=attr, source=src))  # type: ignore[arg-type]
            return ne_mod.extract_rows_ast(
                html,
                RowSchemaAST(domain="", path_prefix="/", base_selector=row_sel, fields=tuple(fields)),
                base_url=base,
            )
        spec = {k: v for k, v in spec.items() if k not in ("__row__", "_row")}
    cols: dict[str, list[str]] = {}
    try:
        from selectolax.lexbor import LexborHTMLParser as HTMLParser

        tree = HTMLParser(html)
        for name, sel in spec.items():
            attr = None
            if "@" in sel:
                sel, attr = sel.rsplit("@", 1)
            nodes = tree.css(sel)
            vals = []
            for n in nodes:
                if attr:
                    v = n.attributes.get(attr, "") or ""
                    if attr in ("href", "src") and v:
                        v = urllib.parse.urljoin(base, v)
                else:
                    v = n.text(deep=True, separator=" ")
                vals.append(re.sub(r"\s+", " ", v).strip())
            cols[name] = vals
    except Exception:
        from lxml import html as LH

        doc = LH.fromstring(html)
        for name, sel in spec.items():
            attr = None
            if "@" in sel:
                sel, attr = sel.rsplit("@", 1)
            nodes = doc.cssselect(sel) if hasattr(doc, "cssselect") else []
            vals = []
            for n in nodes:
                if attr:
                    v = n.get(attr, "")
                    if attr in ("href", "src") and v:
                        v = urllib.parse.urljoin(base, v)
                else:
                    v = n.text_content()
                vals.append(re.sub(r"\s+", " ", v).strip())
            cols[name] = vals

    n = max((len(v) for v in cols.values()), default=0)
    return [{k: (v[i] if i < len(v) else "") for k, v in cols.items()} for i in range(n)]


def extract_jsonld(html: str) -> list:
    out = []
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        raw = m.group(1).strip()
        with contextlib.suppress(Exception):
            out.append(json.loads(raw))
    return out
