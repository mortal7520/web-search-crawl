"""Title leads from language links. Only the search provider can add a new candidate."""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from selectolax.lexbor import LexborHTMLParser

from wsc.kernel.net_guard import scrub_credentials


def _article(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlsplit(url)
        host = re.fullmatch(r"([a-z]{2,3})\.wikipedia\.org", parsed.netloc)
        if (not host or parsed.scheme != "https" or parsed.query or parsed.fragment
                or not parsed.path.startswith("/wiki/")):
            return None
        title = unquote(parsed.path[6:], errors="strict").replace("_", " ")
    except ValueError:
        return None
    # Never turn a link into a search operator, another URL or a command.
    if not re.fullmatch(r"[^\W_][\w ()'’·,-]{1,95}", title) or not title.strip():
        return None
    return host[1], title


def language_titles(url: str, html: str, question: str) -> list[dict[str, str]]:
    """Read only a matching article's own canonical language switcher."""
    original = _article(url)
    if not original or not html or original[1].casefold() != question.casefold():
        return []
    tree = LexborHTMLParser(html)
    canonical = tree.css_first('link[rel="canonical"]')
    if canonical is None or _article(canonical.attributes.get("href") or "") != original:
        return []
    leads = []
    for lang in ("en", "zh", "ja"):
        if lang == original[0]:
            continue
        for node in tree.css(f'a[hreflang="{lang}"]'):
            href = node.attributes.get("href") or ""
            item = _article(href)
            if item and item[0] == lang and item[1].casefold() != original[1].casefold():
                leads.append({"language": lang, "title": item[1], "from": url, "via": href})
                break
    return leads


def locate_title(text: str, title: str) -> dict[str, str | int] | None:
    """Find a literal mention outside URLs. Do not infer identity or independence."""
    for match in re.finditer(re.escape(title), text, re.I):
        pos, end = match.span()
        if pos and (text[pos - 1] in "/=" or (title[0].isascii() and text[pos - 1].isalnum())):
            continue
        if end < len(text) and title[-1].isascii() and text[end].isalnum():
            continue
        start = max(pos - 90, text.rfind("\n", 0, pos) + 1)
        stop = text.find("\n", end)
        stop = min(stop if stop >= 0 else len(text), end + 150)
        return {"start": start, "end": stop, "excerpt": scrub_credentials(text[start:stop])}
    return None


def record_fields(text: str) -> dict[str, dict]:
    """Short, explicitly labelled values in catalogues. Keep the exact source span."""
    fields = {}
    repeated = set()
    for match in re.finditer(r"(?m)^[ \t*-]*\*\*([^*:\n：]{2,42})[:：]\*\*[ \t]+([^\n]{1,100})$", text):
        label, value = (s.strip() for s in match.groups())
        if not label or not value or not any(ch.isdigit() for ch in value) or "://" in value:
            continue
        if label in fields:
            repeated.add(label)
        fields[label] = {"value": scrub_credentials(value), "start": match.start(2), "end": match.end(2)}
    return {k: v for k, v in fields.items() if k not in repeated}
