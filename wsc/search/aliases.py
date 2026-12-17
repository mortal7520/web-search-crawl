"""Title leads from language links. Only the search provider can add a new candidate."""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from markdown_it.helpers import parseLinkDestination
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


def _destinations(text: str):
    # Keep offsets in the original Markdown. A closing ')' can be followed
    # directly by visible text in languages that do not separate words.
    marker = re.compile(r"\]\([ \t]*(?:\r?\n[ \t]*)?|https?://|www\.", re.I)
    token = re.compile(r"[^\s<>]*")
    pos = 0
    while link := marker.search(text, pos):
        pos = link.end()
        if link[0].startswith("]"):
            if text.startswith(")", pos):  # empty destination
                continue
            dest = parseLinkDestination(text, pos, len(text))
            if dest.ok:
                pos = dest.pos
                yield link.start(), pos
                continue
        pos = token.match(text, pos).end()
        yield link.start(), pos


def locate_title(text: str, title: str) -> dict[str, str | int] | None:
    """Find a literal mention outside URLs. Do not infer identity or independence."""
    links = _destinations(text)
    link = next(links, None)
    for match in re.finditer(re.escape(title), text, re.I):
        pos, end = match.span()
        while link and link[1] <= pos:
            link = next(links, None)
        if link and link[0] < end:
            continue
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
    inline = r"[ \t*-]*\*\*([^*:\r\n：]{2,42})[:：]\*\*[ \t]+"
    heading = r"#{2,4} ([^#\r\n]{2,42})[ \t]*\r?\n(?:[ \t]*\r?\n)?"
    # Look ahead at the value so a nested field always gets its own match.
    for match in re.finditer(rf"(?m)^(?:{inline}|{heading})(?=([^\n]{{1,100}})$)", text):
        label, value = (match[1] or match[2]).strip(), match[3].strip()
        if not label or not value or not any(ch.isdigit() for ch in value) or "://" in value:
            continue
        if label in fields:
            repeated.add(label)
        start = match.start(3) + len(match[3]) - len(match[3].lstrip())
        if match[2]:
            if re.fullmatch(r"\*\*[^*]+\*\*", value):
                start += 2
                value = value[2:-2]
            # Heading values must be plain. Do not interpret the next
            # heading, list or nested label as data belonging to this one.
            if not re.fullmatch(r"#?[\w(][\w./:() –-]*", value) or value.endswith(":"):
                continue
        fields[label] = {"value": scrub_credentials(value), "start": start, "end": start + len(value)}
    return {k: v for k, v in fields.items() if k not in repeated}


def identifiers(page: dict) -> list[dict]:
    """Expose literal catalogue identifiers, never an ID inferred from a URL."""
    labels = {"object number", "reference number", "accession number", "inventory number",
              "catalogue number", "catalog number", "isbn", "doi", "馆藏号", "藏品编号", "作品番号"}
    return [{"url": page["url"], "field": label, **field}
            for label, field in record_fields(page["markdown"]).items()
            if label.casefold() in labels and re.fullmatch(r"#?[\w./:() –-]{1,64}", field["value"])]


def compare_titles(leads: list[dict[str, str]], pages: list[dict]) -> dict:
    """Compare non-encyclopedia records after all permitted reads, in either arrival order."""
    mentions = []
    groups: dict[tuple[str, str], list[dict]] = {}
    titles = {}
    for name in leads:
        titles.setdefault(name["title"].casefold(), name)
    for page in pages:
        url = page["url"]
        host = (urlsplit(url).hostname or "").rstrip(".")
        if host == "wikipedia.org" or host.endswith(".wikipedia.org"):
            continue
        fields = None
        for name in titles.values():
            title = name["title"]
            if proof := locate_title(page["markdown"], title):
                mentions.append({"url": url, "title": title, "from": name["from"], **proof})
                if fields is None:
                    fields = record_fields(page["markdown"])
                for label, field in fields.items():
                    groups.setdefault((title, label), []).append({"url": url, **field})
    differences = [
        {"title": title, "field": label, "records": records}
        for (title, label), records in groups.items() if len({r["value"] for r in records}) > 1
    ][:6]
    return {"alternate_titles": leads, "title_mentions": mentions, "differences": differences}
