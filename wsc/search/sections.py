"""Locate passages under a named heading without promoting links or code to claims."""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing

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
            matches = wanted.intersection(terms(title)) | (names & _names(title))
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


def _names(text):
    return set(re.findall(r"(?<!\w)(?:\w+(?:[.-]\w+)+|v\d+)(?!\w)", text.casefold()))


def _conflict(names, path):
    """Do not silently reduce Tira-X to Tira, or Atlas 2.0 to Atlas."""
    for _, heading, matches in path:
        if not matches:
            continue
        labels = _names(re.sub(r"^\d+(?:\.\d+)*\.\s+", "", heading["title"]))
        for name in names - labels:
            if re.fullmatch(r"v?\d+(?:\.\d+)*", name):
                if any(re.fullmatch(r"v?\d+(?:\.\d+)*", v) for v in labels):
                    return True
            elif any(v.split("-")[0] == name.split("-")[0] and "-" in v for v in labels):
                return True
    return False


def locate(text: str, question: str, query: list[str]) -> dict | None:
    """Use title context only for queries that actually name a section."""
    wanted = set(query) - _STOP
    if not wanted or len(text) > 800_000 or not re.search(r"(?m)^ {0,3}(?:#|---|===)", text):
        return None
    names = _names(question[:512])
    candidates = list(_blocks(text, wanted, names))
    if not any(a == b for a, b, _ in candidates):
        return None
    # Keep a distinct subsection ahead of a document-wide name. Never count
    # URL destinations or hidden link titles as occurrences in the paragraph.
    parser = MarkdownIt("commonmark")
    rows = []
    direct = []
    best = ()
    for a, b, path in candidates:
        named = set().union(*(h[2] for h in path))
        if names and _conflict(names, path):
            continue
        # A generic title may match just one word. A full explicit answer
        # under another heading can supply the missing subject.
        if a != b and len(wanted) >= 2 and wanted <= set(terms(text[a:b])):
            visible = _visible(parser, text[a:b])
            tokens = terms(visible)
            if wanted <= set(tokens) and names <= (_names(visible) | named):
                direct.append((a, b, path, named, tokens))
        if not named:
            continue
        strength = (len(named & names), len(named))
        if strength < best:
            continue
        if strength > best:
            rows.clear()
            best = strength
        if a == b:
            continue
        visible = _visible(parser, text[a:b])
        if visible.strip():
            rows.append((a, b, path, named, terms(visible)))
    if not rows and not direct:
        return {"error": "section_without_prose" if best else "section_identity_mismatch"}
    with closing(sqlite3.connect(":memory:")) as db:
        selected = _select(db, rows or direct, text, query, wanted)
        if rows and direct and selected.get("unmatched_terms"):
            return _select_direct(direct[0], text, query)
        return selected


def _select_direct(row, text, query):
    a, b, path, named, tokens = row
    return {"start": a, "end": b, "excerpt": scrub_credentials(text[a:b]),
            "matched": [w for w in query if w in tokens], "section": [h[1] for h in path],
            "heading_matches": sorted(named)}


def _select(db, rows, text, query, wanted):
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
        return len(novel), len(matched[i] & wanted), len(wanted.intersection(rows[i][4]))

    idx = max(range(len(rows)), key=score)
    _, _, path, named, _ = rows[idx]
    result = _select_direct(rows[idx], text, query)
    result["matched"] = [w for w in query if w in matched[idx]]
    missing = wanted - (named | matched[idx])
    # Keep another relevant paragraph only inside the same section.
    others = [i for i, row in enumerate(rows) if i != idx and row[2][-1][1] is path[-1][1]]
    if others and missing:
        j = max(others, key=lambda i: len(missing & matched[i]))
        if extra := missing & matched[j]:
            c, d = rows[j][:2]
            result["additional"] = {"start": c, "end": d, "excerpt": scrub_credentials(text[c:d]),
                                    "shared_terms": sorted(matched[j] & matched[idx]),
                                    "additional_matches": sorted(extra)}
            missing -= extra
    if missing:
        result["unmatched_terms"] = sorted(missing)
    return result
