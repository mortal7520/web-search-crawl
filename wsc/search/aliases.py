"""Title leads from language links. Only the search provider can add a new candidate."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote, unquote, urlsplit

from markdown_it.helpers import parseLinkDestination
from selectolax.lexbor import LexborHTMLParser

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.sections import Paragraphs, label_span, navigation_caption, prose_span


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


def work_locator(title: str) -> str:
    """Only a literal user title can supply this lookup, never a discovered name."""
    if not re.search(r"[\u3400-\u9fff]", title) or not re.fullmatch(r"[\w '’·-]{2,96}", title):
        return ""
    return "https://zh.wikipedia.org/wiki/" + quote(title.replace(" ", "_"))


def language_titles(url: str, html: str, question: str, *, work: bool = False) -> list[dict[str, str]]:
    """Read only a matching article's own canonical language switcher."""
    original = _article(url)
    if not original or not html or original[1].casefold() != question.casefold():
        return []
    tree = LexborHTMLParser(html)
    canonical = tree.css_first('link[rel="canonical"]')
    subject = canonical and _article(canonical.attributes.get("href") or "")
    if not subject or subject[0] != original[0]:
        return []
    if work:
        # A literal Chinese title can resolve to a different script or to
        # an unrelated place or species. Keep only explicitly named works.
        heading = tree.css_first("#firstHeading")
        intro = next((p.text(strip=True) for p in tree.css(".mw-parser-output > p")
                      if p.text(strip=True)), "")
        named = re.match(r"《([\w '’·-]{1,96})》", intro)
        if (not heading or heading.text(strip=True) != subject[1] or not named
                or subject[1] not in {original[1], named[1]}):
            return []
    elif subject != original:
        return []
    leads = []
    if work and named[1] != subject[1]:
        # Regional variants can change the first sentence but not the URL.
        leads.append({"language": original[0], "title": named[1], "from": url,
                      "article": subject[1], "via": url})
    for lang in ("en", "zh", "ja"):
        if lang == original[0]:
            continue
        selector = f'a[hreflang="{lang}"]'
        for node in tree.css(".interlanguage-link " + selector if work else selector):
            href = node.attributes.get("href") or ""
            item = _article(href)
            if item and item[0] == lang and item[1].casefold() != original[1].casefold():
                leads.append({"language": lang, "title": item[1], "from": url, "via": href})
                if work:
                    leads[-1]["article"] = subject[1]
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


def _mentions(text: str, title: str, exact: bool, *, wrap=False):
    """Offsets of literal mentions outside URLs and link destinations."""
    links = _destinations(text)
    link = next(links, None)
    pattern = re.escape(title)
    if wrap:
        # A word gap may be a soft line wrap. Keep original offsets, punctuation
        # and case. Never bridge blank lines or concatenate words without a gap.
        pattern = r"(?: |[ \t]{0,3}\r?\n[ \t]{0,3})".join(map(re.escape, title.split(" ")))
    for match in re.finditer(pattern, text, 0 if exact else re.I):
        pos, end = match.span()
        while link and link[1] <= pos:
            link = next(links, None)
        if link and link[0] < end:
            continue
        if not exact and pos and (text[pos - 1] in "/=" or (title[0].isascii() and text[pos - 1].isalnum())):
            continue
        if not exact and end < len(text) and title[-1].isascii() and text[end].isalnum():
            continue
        yield pos, end


def locate_title(text: str, title: str, *, exact: bool = False, wrap: bool = False,
                 whole: bool = False, body_start: int = 0, name_only: bool = False,
                 paragraphs: Paragraphs | None = None) -> dict[str, str | int] | None:
    """Find a literal mention outside URLs. Do not infer identity or independence."""
    heading = label = None
    def matches():
        yield from _mentions(text, title, exact, wrap=wrap)
        if exact and not wrap and re.fullmatch(r"\S+(?: \S+)+", title):
            for a, b in _mentions(text, title, True, wrap=True):
                if "\n" in text[a:b]:
                    yield a, b

    for pos, end in matches():
        if whole:
            # Whole identifier checks must not break exact fragment searches
            # or require spaces between a Chinese sentence and a Latin name.
            if ((pos and _word(text[pos-1]) and _word(text[pos])) or
                    (end < len(text) and _word(text[end-1]) and _word(text[end]))):
                continue
        if name_only:
            # A bare hostname, mail address or path is not evidence of a
            # product name. A sentence-final period remains punctuation.
            if ((pos and text[pos - 1] in "./@=")
                    or (end < len(text) and text[end] in "/@=")
                    or (end + 1 < len(text) and text[end] in ".-" and _word(text[end + 1]))):
                continue
        start = max(pos - 90, text.rfind("\n", 0, pos) + 1)
        stop = text.find("\n", end)
        stop = min(stop if stop >= 0 else len(text), end + 150)
        point = {"start": start, "end": stop, "excerpt": scrub_credentials(text[start:stop])}
        if "\n" in text[pos:end]:
            point["match"] = "soft_wrap"
        if whole:
            if navigation_caption(text, start, stop):
                continue
            if label_span(text, start, stop):
                label = label or {**point, "link_only": True}
                continue
            if start < body_start or point["excerpt"].lstrip().startswith("#"):
                heading = heading or point
                continue
            a, b = prose_span(text, start, stop, paragraphs)
            if a >= body_start and (a, b) != (start, stop):
                point.update(start=a, end=b, excerpt=text[a:b])
        return point
    return heading or label


def locate_conditions(text: str, terms, body_start: int) -> dict[str, dict]:
    """Reuse text already located for other checks, without dropping any original hits."""
    if not terms:
        return {}
    paragraphs = Paragraphs(text)
    found: dict[str, dict] = {}
    for term in terms:
        point = locate_title(text, term, exact=True, whole=True, body_start=body_start, paragraphs=paragraphs)
        if point and point["excerpt"] == text[point["start"]:point["end"]]:
            found[term] = point
    if len(found) < 2:
        return found

    # A clipped word, heading, link or embedded example must not become
    # evidence merely because of a neighbouring hit. Use intact prose only.
    starts = {p["start"] for p in found.values() if not p.get("link_only")}
    if len(starts) < 2:
        return found
    blocks = {a: b for a, b, level in paragraphs.ranges if not level and a in starts}
    best = {}
    for owner, point in found.items():
        stop = blocks.get(point["start"])
        raw = point["excerpt"]
        if (not stop or point["end"] > stop or text[point["end"]:stop].strip()
                or any(c in raw for c in "[<`") or point.get("link_only")):
            continue
        peers = [term for term, other in found.items()
                 if not other.get("link_only") and term != owner
                 and not (point["start"] < body_start <= other["start"])
                 and term in raw and locate_title(raw, term, exact=True, whole=True)]
        # Count distinct phrases, not the words already inside a longer check.
        checks = [owner, *peers]
        distinct = [t for t in checks if not any(
            t != u and t in u and locate_title(u, t, exact=True, whole=True) for u in checks)]
        if len(distinct) < 2:
            continue
        score = (-len(distinct), point["start"])
        for term in distinct:
            if term not in best or score < best[term][0]:
                best[term] = score, point
    for term, (_, point) in best.items():
        if point["start"] != found[term]["start"]:
            point.setdefault("also", []).append(term)
    return found


def _word(char):
    return char == "_" or ((char.isalnum() or unicodedata.combining(char))
                           and unicodedata.east_asian_width(char) not in {"W", "F"})


def signature_excerpt(text: str, name: str, terms: tuple[str, ...]) -> dict | None:
    """Bind requested text to one signature, never to a sibling on the same page."""
    short = ".".join(name.split(".")[-2:])
    for line in re.finditer(r"(?m)^[^\r\n]+", text):
        if line.end() - line.start() > 2048:
            continue
        raw = line[0]
        if not all(term in raw for term in terms):
            continue
        head, sep, tail = raw.strip().partition("(")
        if not sep or head not in {name, short}:
            continue
        args, close, rest = tail.partition(")")
        # An abbreviated name needs a matching local definition anchor.
        if not close or "(" in args:
            continue
        if (head != name or rest) and not re.fullmatch(r"\[¶\]\(#" + re.escape(name) + r'(?:\s+"[^"]*")?\)', rest):
            continue
        if not all(any(_mentions(args, term, True)) for term in terms):
            continue
        return dict(start=line.start(), end=line.end(), excerpt=scrub_credentials(raw))
    return None


def shared_excerpt(text: str, terms: tuple[str, ...], query: str) -> dict | None:
    """Prefer one short line containing all terms, close to the subject if possible."""
    from heapq import merge

    if not all(term in text for term in terms):
        return None

    def positions(term):
        for start, end in _mentions(text, term, True):
            yield start, end, term

    subject = re.sub(r"(?i)(?:^|\s)site:\S+", "", query).strip()
    names = {subject, ".".join(subject.split(".")[-2:])} - {""}
    latest = {}
    best = None
    for start, end, term in merge(*(positions(t) for t in terms)):
        latest[term] = (start, end)
        if len(latest) < len(terms):
            continue
        left = min(p[0] for p in latest.values())
        right = max(p[1] for p in latest.values())
        if right - left > 512 or "\n" in text[left:right]:
            continue
        a = text.rfind("\n", max(0, left - 120), left) + 1 or max(0, left - 120)
        b = text.find("\n", right, right + 120)
        b = b if b >= 0 else min(len(text), right + 120)
        rank = (not any(name in text[a:b] for name in names), right - left, left)
        if best is None or rank < best[0]:
            best = rank, a, b
    if best:
        _, a, b = best
        return dict(start=a, end=b, excerpt=scrub_credentials(text[a:b]))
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
        start = match.start(3) + len(match[3]) - len(match[3].lstrip())
        if re.fullmatch(r"\*\*[^*]+\*\*", value):
            start += 2
            value = value[2:-2]
        if match[2]:
            # Heading values must be plain. Do not interpret the next
            # heading, list or nested label as data belonging to this one.
            if not re.fullmatch(r"#?[\w(][\w./:() –-]*", value) or value.endswith(":"):
                continue
        if label in fields:
            repeated.add(label)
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
