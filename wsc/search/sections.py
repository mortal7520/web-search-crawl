"""Locate passages under a named heading without promoting links or code to claims."""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from functools import cached_property

from markdown_it import MarkdownIt

from wsc.kernel.net_guard import scrub_credentials

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_LINK = re.compile(r"https?://\S+")
_STOP = frozenset("the and with how what does for from are can on in to of or is as".split())


def terms(text: str) -> list[str]:
    tokens = []
    for word in _WORD.findall(_LINK.sub(" ", text.casefold())):
        if "\u3400" <= word[0] <= "\u9fff":
            tokens.extend(word[i:i+2] for i in range(len(word) - 1))
        elif 2 <= len(word) <= 64:
            tokens.append(word)
    return tokens


def topic_terms(query: str) -> set[str]:
    """Literal cues for reading priority, not a parser for hard constraints."""
    text = re.sub(r"(?:^|\s)site:\S+", " ", query, flags=re.I)
    return set(list(dict.fromkeys(terms(text[:512])))[:32]) - _STOP


def _visible(parser, raw, heading=False):
    if not any(c in raw for c in "[<!"):
        return raw
    words, outside = [], []
    linked = False
    for token in parser.parseInline(raw)[0].children or ():
        if token.type in {"link_open", "link_close"}:
            linked = token.type == "link_open"
        elif token.type in {"text", "code_inline"}:
            words.append(token.content)
            if not linked:
                outside.append(token.content)
    if not heading and not any(c.isalnum() for c in "".join(outside)):
        return ""
    return " ".join(words)


def pdf_reading(raw: str) -> tuple[str, list[int]]:
    """Visible letters and their exact source positions, matching the PDFium lookup convention."""
    keep = [i for i, c in enumerate(raw)
            if not (c in "\x02\u00ad" and i and i + 1 < len(raw)
                    and raw[i - 1].isalpha() and raw[i + 1].isalpha())]
    return "".join(raw[i] for i in keep), keep


def link_label_only(raw: str) -> bool:
    """A list of links may locate another article, not support what it says."""
    if "](" not in raw:
        return False
    parser = MarkdownIt("commonmark")
    inline = [t for t in parser.parse(raw.strip()) if t.type == "inline"]
    return bool(inline and any(t.type in {"link_open", "image"} for row in inline for t in row.children or ())
                and not any(_visible(parser, row.content) for row in inline))


def navigation_caption(text: str, start: int, end: int) -> bool:
    """A plain category between linked siblings in the menu before the article.

    Bound the block parse. Keep ordinary lists, prose, examples and ambiguous
    boundaries. Exact fragment retrieval need not use this evidence filter.
    """
    if not 0 < start < end <= 16384 or end - start > 100:
        return False
    line = text[start:end].strip()
    if (not line.startswith(("* ", "- ", "+ ")) or "\n" in line
            or not all(c.isalnum() or c in " -_" for c in line[2:])):
        return False
    before = text[max(0, start - 1024):start].splitlines()
    after = text[end:end + 1024].splitlines()
    if len(before) < 2 or len(after) < 3:
        return False
    if not all(link_label_only(row) for row in (*before[-2:], *after[1:3])):
        return False
    sample = text[:16384]
    if len(sample) < len(text):
        sample = sample.rpartition("\n")[0]
    row = text.count("\n", 0, start)
    siblings = {}
    for token in MarkdownIt("commonmark").disable("inline").parse(sample):
        if token.type == "heading_open" and not token.level:
            return len(siblings) == 5 and len(set(siblings.values())) == 1
        if token.type == "list_item_open" and token.map and abs(token.map[0] - row) <= 2:
            siblings[token.map[0]] = token.level
    return False


def label_span(text: str, start: int, end: int) -> bool:
    """A clipped excerpt or proposal can omit the link destination on its own line."""
    if link_label_only(text[start:end]):
        return True
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end)
    right = len(text) if right < 0 else right
    return (left != start or right != end) and link_label_only(text[left:right])


SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])|\n[ \t]*\n")


class Paragraphs:
    """Document-scoped line map. Release it with the lookup, never cache a page globally."""
    def __init__(self, text: str):
        self.text = text

    @cached_property
    def ranges(self) -> list[tuple[int, int, int]]:
        if len(self.text) > 800_000:
            return []
        offsets = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", self.text)), len(self.text)]
        blocks = MarkdownIt("commonmark").disable("inline").enable("table").parse(self.text)
        return [(offsets[t.map[0]], offsets[t.map[1]], t.level)
                for t in blocks if t.type == "paragraph_open" and t.map]


def prose_span(text: str, start: int, end: int, paragraphs: Paragraphs | None = None,
               *, following=False) -> tuple[int, int]:
    """Limit excerpt length, not the context needed to identify a table, list or fence."""
    original = start, end
    if end - start >= 600 or (not start and end == len(text)):
        return original
    lo = 0 if start <= 600 else (text.find("\n", start - 601, start) + 1 or start)
    hi = len(text) if len(text) - end <= 600 else max(end, text.rfind("\n", end, end + 601))
    for a, b, level in (paragraphs or Paragraphs(text)).ranges:
        if a > start:
            break
        if end > b:
            continue
        a, b = max(a, lo), min(b, hi)
        # A hard break inside a paragraph is an explicit boundary. Do not
        # collect a link-only menu or reveal a redacted neighbour.
        for line in re.finditer(r"[^\n]*\n?", text[a:b]):
            left, right = a + line.start(), a + line.end()
            raw = line.group().rstrip("\r\n")
            if not raw:
                continue
            hard = raw.endswith(("  ", "\\"))
            menu = "](" in raw and link_label_only(raw)
            if right <= start and (hard or menu):
                lo = right
            if (left >= end and menu) or (right >= end and hard):
                b = max(end, left if menu else left + len(raw))
                break
        a = max(a, lo)
        b = max(end, a + len(text[a:b].rstrip("\r\n")))
        for sep in SENTENCE_BREAK.finditer(text, a, b):
            if sep.end() <= start:
                if not (level and text[a:sep.start()].strip().removesuffix(".").isdigit()):
                    a = sep.end()
            elif sep.start() >= end or (sep.start() == end - 1 and text[end - 1] == "\r"):
                if following:
                    # A related passage can include the next sentence in this paragraph.
                    following = False
                    continue
                b = max(end, sep.start())
                break
        if scrub_credentials(text[a:b]) != text[a:b]:
            break
        if b - a > 600:
            # Very long unpunctuated paragraphs still have a neighbouring
            # line on each side. Keep whole lines or the original selection.
            a = max(a, text.rfind("\n", a, max(a, start - 1)) + 1)
            stop = text.find("\n", end + 1, b)
            if stop >= 0:
                b = stop
        if b - a <= 600:
            return a, b
        break
    return original


def main_heading(text: str) -> dict | None:
    """First top-level H1 and its Markdown span, excluding quoted or fenced examples."""
    sample = text[:16384]
    if len(sample) < len(text):
        sample = sample.rpartition("\n")[0]
    parser = MarkdownIt("commonmark")
    tokens = parser.parse(sample)
    for i, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag != "h1" or token.level or not token.map:
            continue
        lines = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", sample)), len(sample)]
        start, end = (lines[n] for n in token.map)
        label = _visible(parser, tokens[i + 1].content[:512], heading=True)
        return {"title": scrub_credentials(" ".join(label.split()))[:240], "start": start, "end": end}
    return None


def _blocks(text, wanted, names):
    """Use CommonMark line maps, never offsets in rendered or normalized text."""
    offsets = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", text)), len(text)]
    blocks = MarkdownIt("commonmark").disable("inline").parse(text)
    parser = MarkdownIt("commonmark")
    stack = []
    for i, block in enumerate(blocks):
        if not block.map:
            continue
        start, end = (offsets[n] for n in block.map)
        if block.type == "heading_open" and block.level == 0:
            level = int(block.tag[1:])
            while stack and stack[-1][0] >= level:
                stack.pop()[1]["end"] = start
            label = _visible(parser, blocks[i + 1].content[:512], heading=True)
            title = " ".join(scrub_credentials(label).split()).rstrip(" ¶")[:160]
            matches = wanted.intersection(_scoped_terms(title)) | (names & _names(title))
            stack.append((level, {"title": title, "start": start, "end": len(text)},
                          matches))
            if matches:
                # A named chapter with only code is still a boundary. Never
                # fall through to prose about an unrelated sibling.
                yield start, start, tuple(stack)
        elif block.type == "paragraph_open" and stack:
            while start < end:
                stop = min(start + 480, end)
                if stop < end:
                    cut = max(text.rfind(c, start + 240, stop) for c in ("。", ". ", "\n", " "))
                    if cut >= 0:
                        stop = cut + 1
                raw = text[start:stop].rstrip()
                if len(raw) >= 8:
                    yield start, start + len(raw), tuple(stack)
                start = stop


_VERSION = re.compile(r"(?<![\w.-])v(\d+(?:\.\d+)*)(?!\w|[.-]\w)", re.I)


def list_definitions(text: str) -> dict:
    """Unique labelled list entries, with spans in the original Markdown."""
    if len(text) > 250_000 or "**" not in text:
        return {}
    lines = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", text)), len(text)]
    parser = MarkdownIt("commonmark")
    blocks = MarkdownIt("commonmark").disable("inline").parse(text)
    items = {}
    for i, block in enumerate(blocks):
        if (i < 2 or block.type != "inline" or not block.map or blocks[i-2].type != "list_item_open"
                or blocks[i-1].type != "paragraph_open" or blocks[i-2].level != 1):
            continue
        label = re.match(r"^\*\*([\w][\w .-]{1,59})\*\*[.:：。]\s+", block.content)
        if not label:
            continue
        name = label[1]
        if name in items:
            items[name] = None
            continue
        items[name] = None
        a, b = (lines[n] for n in block.map)
        raw = text[a:b].rstrip()
        if len(raw) > 700 or scrub_credentials(raw) != raw:
            continue
        visible = _visible(parser, block.content[label.end():])
        if visible:
            items[name] = (a, a + len(raw), visible)
    return {name: row for name, row in items.items() if row}


def section_topic(text: str, offset: int) -> dict | None:
    """A local index lookup key, never a new query string or destination."""
    if len(text) > 250_000:
        return None
    for a, b, path in _blocks(text, set(), set()):
        if a <= offset < b:
            heading = path[-1][1]
            topic = re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", heading["title"])
            if 3 <= len(topic) <= 90 and re.fullmatch(r"[\w -]+", topic):
                return {"start": heading["start"], "title": heading["title"], "topic": topic}
            return None
    return None


def siblings(text: str, offset: int):
    """Prose under a different heading with the same level and parent."""
    if len(text) > 800_000 or not re.search(r"(?m)^ {0,3}(?:#|---|===)", text):
        return
    rows = list(_blocks(text, set(), set()))
    home = next((path for a, b, path in rows if a <= offset < b), None)
    if not home:
        return
    parser = MarkdownIt("commonmark")
    level, heading, _ = home[-1]
    for a, b, path in rows:
        other = path[-1][1]
        if (path[-1][0] != level or path[:-1] != home[:-1] or other is heading
                or other["title"].casefold() == heading["title"].casefold()
                or abs(a - offset) > 16000):
            continue
        # A clipped paragraph could leave the exception out of the quote.
        if (a and text[a-1] != "\n") or (b < len(text) and text[b] not in "\r\n"):
            continue
        if visible := _visible(parser, text[a:b]):
            yield heading, other, a, b, visible


def _names(text, *, question=False):
    # Match the full suffix, including prerelease labels. A bare count in a
    # question stays optional; an explicit version needs a literal witness.
    values = re.findall(r"(?<!\w)(?:\w+(?:[.-]\w+)+|v?\d+)(?!\w)", text.casefold())
    return {_VERSION.sub(r"\1", v) for v in values if not question or not v.isdecimal()}


def _scoped_terms(text):
    text = _VERSION.sub(r"\1", text)
    return terms(text) + re.findall(r"(?<![\w.])\d(?![\w.])", text)


def _numbered(text):
    return re.findall(r"\b([^\W\d_]\w*)\s+(v?\d\w*(?:[.-]\w+)*)\b", _VERSION.sub(r"\1", text.casefold()))


def _conflict(names, numbered, path):
    """Do not silently reduce Tira-X to Tira, or Atlas 2.0 to Atlas."""
    for _, heading, matches in path:
        if not matches:
            continue
        title = re.sub(r"^\d+(?:\.\d+)*\.\s+", "", heading["title"])
        # A missing count or year is a coverage gap. Only reject a different
        # number when both texts attach it to the same label. Compare the
        # complete literal; a release family need not name a specific build.
        if any(k in numbered and v not in numbered[k] for k, v in _numbered(title)):
            return True
        labels = _names(title)
        for name in names - labels:
            if re.fullmatch(r"v?\d+(?:\.\d+)*", name):
                if any(re.fullmatch(r"v?\d+(?:\.\d+)*", v) for v in labels):
                    return True
            elif any(re.split(r"[.-]", v)[0] == re.split(r"[.-]", name)[0] for v in labels):
                return True
    return False


def locate(text: str, question: str) -> dict | None:
    """Use title context only for queries that actually name a section."""
    if len(text) > 800_000 or not re.search(r"(?m)^ {0,3}(?:#|---|===)", text):
        return None
    names = _names(question[:512], question=True)
    numbered = {}
    for key, value in _numbered(question):
        numbered.setdefault(key, set()).add(value)
    query = list(dict.fromkeys(_scoped_terms(question)))[:32]
    wanted = set(query) - _STOP
    if not wanted:
        return None
    candidates = list(_blocks(text, wanted, names))
    if not any(a == b for a, b, _ in candidates):
        return None
    # Keep a distinct subsection ahead of a document-wide name. Never count
    # URL destinations or hidden link titles as occurrences in the paragraph.
    parser = MarkdownIt("commonmark")
    rows = []
    best = ()
    for a, b, path in candidates:
        named = set().union(*(h[2] for h in path))
        if (names or numbered) and _conflict(names, numbered, path):
            continue
        strength = (len(named & names), len(named)) if named else ()
        if a == b:
            if names <= named:
                best = max(best, strength)
            continue
        visible = _visible(parser, text[a:b])
        if not visible.strip() or (names and not names <= (named | _names(visible))):
            continue
        best = max(best, strength)
        rows.append((a, b, path, named, _scoped_terms(visible), strength))
    if not rows:
        return {"error": "section_identity_mismatch" if not best else "section_without_prose"}
    with closing(sqlite3.connect(":memory:")) as db:
        return _select(db, rows, text, query, wanted, best, not names and not numbered)


def _select(db, rows, text, query, wanted, best, unversioned):
    # Index query words too, so the same Porter tokenizer maps both plural
    # forms and literal identifiers back to the user's original query terms.
    db.execute("CREATE VIRTUAL TABLE chunks USING fts5(body, tokenize='porter unicode61')")
    db.execute("CREATE VIRTUAL TABLE vocab USING fts5vocab(chunks, instance)")
    db.executemany("INSERT INTO chunks VALUES(?)", ((w,) for w in query))
    stems = {}
    for i, stem in db.execute("SELECT doc,term FROM vocab"):
        stems.setdefault(stem, set()).add(query[i-1])
    db.executemany("INSERT INTO chunks VALUES(?)", ((" ".join(row[4]),) for row in rows))
    matched = [set() for _ in rows]
    for i, stem in db.execute("SELECT doc,term FROM vocab WHERE doc>?", (len(query),)):
        if stem in stems:
            matched[i-len(query)-1].update(stems[stem])

    def score(i):
        novel = (matched[i] & wanted) - rows[i][3]
        literal = wanted.intersection(rows[i][4])
        return len(novel), len(novel & literal), len(matched[i] & wanted), len(literal)

    # Compare explicit answers under other headings with the same tokenizer.
    # A partial word match outside the requested section never suffices.
    main = [i for i, row in enumerate(rows) if best and row[5] == best]
    complete = [i for i, hits in enumerate(matched) if wanted <= hits]
    paragraphs = Paragraphs(text)
    if not main and not complete and best and unversioned and (book := main_heading(text)):
        # A title immediately followed by a chapter may be two H1s. Never
        # transfer the title to a neighbour. Require the paragraph itself
        # to repeat all available cues, and show the actual chapter path.
        present = wanted.intersection(w for hits in matched for w in hits)
        title = wanted.intersection(_scoped_terms(book["title"]))
        if title and title < present:
            after = re.compile(r"(?:[ \t]*\r?\n)*").match(text, book["end"]).end()
            # Only complete plain paragraphs qualify. Parsing an isolated
            # line would lose Markdown references and multi-line links.
            plain = {(a, a + len(text[a:b].rstrip())) for a, b, level in paragraphs.ranges
                     if not level and not any(c in text[a:b].casefold() for c in ("[", "]", "<", ">", "://", "www."))}
            main = [i for i, (a, b, path, _, words, _) in enumerate(rows)
                    if len(path) == 1 and path[0][0] == 1 and path[0][1]["start"] == after
                    and (a, b) in plain and present <= matched[i]
                    and title.issubset(words) and (present - title).intersection(words)]
    if not main and not complete:
        return {"error": "section_without_prose" if best else "section_identity_mismatch"}
    idx = max(main or complete, key=score)
    if complete and wanted - (rows[idx][3] | matched[idx]):
        idx = max(complete, key=score)
    a, b, path, named = rows[idx][:4]
    if not label_span(text, a, b):
        a, b = prose_span(text, a, b, paragraphs)
    result = {"start": a, "end": b, "excerpt": scrub_credentials(text[a:b]),
              "matched": [w for w in query if w in matched[idx]],
              "section": [h[1] for h in path], "heading_matches": sorted(named)}
    missing = wanted - (named | matched[idx])
    # Keep another relevant paragraph only inside the same section.
    others = [i for i, row in enumerate(rows) if i != idx and row[2][-1][1] is path[-1][1]]
    if others and missing:
        j = max(others, key=lambda i: len(missing & matched[i]))
        if extra := missing & matched[j]:
            c, d = rows[j][:2]
            if not label_span(text, c, d):
                c, d = prose_span(text, c, d, paragraphs)
            if a <= c and d <= b:
                result["matched"].extend(sorted(extra))
            else:
                result["additional"] = {"start": c, "end": d, "excerpt": scrub_credentials(text[c:d]),
                                        "shared_terms": sorted(matched[j] & matched[idx]),
                                        "additional_matches": sorted(extra)}
            missing -= extra
    if missing:
        result["unmatched_terms"] = sorted(missing)
    return result
