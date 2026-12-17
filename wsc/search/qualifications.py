"""Find stated capabilities and qualifications. Never infer logical contradiction."""
from __future__ import annotations

import re
import sqlite3
from bisect import bisect_right
from contextlib import closing

from markdown_it import MarkdownIt

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.brief import _terms
from wsc.search.sections import _visible, list_definitions, siblings, topic_terms

# Only explicit language qualifies. In particular "does not block" can be an
# advantage. Negation alone does not tell us whether a claim is challenged.
_LIMIT = re.compile(
    r"\b(?:(?:(?:do|does|did|will) not|(?:do|does|did|wo)n['’]t) (?:work|support|apply|allow|run|accept|include)"
    r"|cannot|can't|unsupported|not (?:available|supported|compatible|allowed|suitable)"
    r"|only (?:works?|supports?|available|applies)|incompatible|must not)\b"
    r"|不支持|无法|不能|不可用|不适用|不兼容|仅支持|仅适用于|不得|只能", re.I)
_CONTRAST = re.compile(r"\b(?:whereas|but) [^.!?]{1,100}\b(?:does|do|is|are) not(?: yet| currently| today)?[.!?]?$", re.I)
_CONDITION = re.compile(r"\b(?:requires?|must|unless|except when|only if)\b|必须|需要|除非|仅当", re.I)
_CAPABILITY = re.compile(
    r"\b(?:(?:have|has) support for|supports|support(?! (?:for|on|of|in)\b)|(?:are|is) available (?:on|for)|provides?|allows?|enables?|works? (?:with|on)|can (?:be|run|use|handle|read|write))\b"
    r"|支持|能够|可用于|可以|允许|提供", re.I)
_STOP = set("the and for with from has have does can are how what this that only supports support "
            "work works use using will you limitations 支持 可以 能否 是否 什么 如何 使用".split())
_SENTENCE = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])|\n[ \t]*\n")
_BOUND = re.compile(
    r"\b(?:can only|only (?:one|a single)|"
    r"(?:but|and) (?:all )?within (?:that |a )?single|at most|limited to|no \w+ can)\b|最多|至多|仅限|只能", re.I)
_LATIN = r"[A-Za-z][A-Za-z0-9]{1,39}"
_NAME = rf"(?:{_LATIN}|[\u3400-\u9fff]{{2,16}})"


def comparison_subjects(query: str) -> tuple[str, ...]:
    """Explicit pairs only. Do not guess names from snippets, site filters or domains."""
    text = re.sub(r"(?:^|\s)site:\S+", " ", query[:512], flags=re.I)
    pairs = re.findall(rf"(?<![\w.-])({_NAME})\s+(?i:vs\.?|versus|[与和跟])\s+({_NAME})(?![\w.-])", text)
    if not pairs:
        # Without spaces, 和 may itself be part of a Chinese name.
        pairs = re.findall(rf"(?<![A-Za-z0-9_.-])({_LATIN})(?:\s*[与和跟]\s*|\s+(?i:vs\.?|versus)\s+)"
                           rf"({_LATIN})(?![A-Za-z0-9_.-])", text)
    if len(pairs) != 1:
        return ()
    a, b = pairs[0]
    return (a, b) if a.casefold() != b.casefold() else ()


def concurrent_writers(query):
    """Require both the execution unit and the operation. Threads are not processes."""
    if re.search(r"线程|串行|轮流|不要|无需|不需要|没有|不同时|\b(?:thread\w*|not|without|sequential\w*)\b", query, re.I):
        return False
    return all(re.search(pattern, query, re.I) for pattern in (
        r"(?:多|两|不同|独立|各个|多个|两个)[^，。？,?\n]{0,10}进程|\b(?:multiple|two|separate|different) (?:\w+ ){0,2}processes\b",
        r"同时|并发|并行|\b(?:simultaneous\w*|concurrent\w*|parallel)\b",
        r"写入|同时写|并发写|并行写|\b(?:writ(?:e|es|ers?|ing))\b",
    ))


def writer_limits(manuals):
    """Compare explicit upper bounds only. Never infer global impossibility."""
    rows = []
    for item in manuals:
        point = item.get("qualification")
        if not point:
            continue
        text = " ".join(re.sub(r"https?://\S+", "", point["excerpt"]).split()).lower()
        if re.search(r"\b(?:not|unless|except|formerly|previously|whether|no longer)\b|\?", text):
            continue
        if re.search(r"\bonly one (?:simultaneous |concurrent )?write transaction\b", text):
            bound = "transaction"
        elif re.search(r"\b(?:within (?:that |a )?single writer process|only one writer process)\b", text):
            bound = "process"
        else:
            continue
        rows.append(dict(subject=item["subject"], bound=bound, **{k: point[k] for k in ("url", "excerpt", "start", "end")}))
    return rows


def deployment_condition(page, subject):
    """Find an explicit deployment change on the related publisher page."""
    for a, b, sentence in prose_sentences(page["markdown"], {"server", "client"}):
        if (re.search(rf"\b{re.escape(subject)}\b", sentence, re.I)
                and re.search(r"\bserver\b", sentence, re.I)
                and re.search(r"\bclients?\b", sentence, re.I)
                and not re.search(r"\b(?:not|unless|unsupported|cannot)\b", sentence, re.I)
                and scrub_credentials(page["markdown"][a:b]) == page["markdown"][a:b]):
            return dict(url=page["url"], subject=subject, start=a, end=b, excerpt=page["markdown"][a:b])


def _subject(query: str) -> tuple[set[str], set[str]]:
    plain = re.sub(r"(?:^|\s)site:\S+", " ", query[:512], flags=re.I)
    terms = set(_terms(plain)) - _STOP
    ids = {token.casefold() for token in re.findall(r"\b[A-Za-z][A-Za-z0-9]{2,}\b", plain)
           if token.isupper() or any(c.isdigit() for c in token) or re.search("[a-z][A-Z]", token)}
    return terms, ids & terms


def _matches(terms: set[str], sentences: list[tuple]) -> list[set[str]]:
    """Use SQLite's English Porter tokenizer for inflections, reporting query terms."""
    tokens = [set(_terms(row[2])) for row in sentences]
    matched = [terms.intersection(words) for words in tokens]
    if not sentences or not any(w.isascii() and w.isalpha() for w in terms):
        return matched
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE words USING fts5(body, tokenize='porter')")
            db.execute("CREATE VIRTUAL TABLE stems USING fts5vocab(words, instance)")
            query = sorted(w for w in terms if w.isascii() and w.isalpha())
            db.executemany("INSERT INTO words VALUES (?)", ((w,) for w in query))
            by_stem = {stem: query[i-1] for i, stem in db.execute("SELECT doc, term FROM stems")}
            db.executemany("INSERT INTO words VALUES (?)", ((" ".join(row),) for row in tokens))
            for i, stem in db.execute("SELECT doc, term FROM stems WHERE doc > ?", (len(query),)):
                if stem in by_stem:
                    matched[i-len(query)-1].add(by_stem[stem])
    except sqlite3.OperationalError:
        # Without the optional tokenizer the original exact matches still work.
        pass
    return matched


def _non_prose(text: str) -> tuple[list[int], list[int]]:
    """Offsets of headings and code. Block parsing does not render or execute markup."""
    lines = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", text)), len(text)]
    starts, ends = [], []
    for block in MarkdownIt("commonmark").disable("inline").parse(text):
        if block.type in {"heading_open", "fence", "code_block", "html_block"} and block.map:
            if block.type == "html_block" and re.fullmatch(
                    r"<(details|div|p)>[^<>]+</\1>\s*", block.content, re.I):
                # Preserve plain prose with a single, attribute-free wrapper.
                # Never interpret arbitrary markup or scripts as evidence.
                continue
            starts.append(lines[block.map[0]])
            ends.append(lines[block.map[1]])
    return starts, ends


def prose_sentences(text: str, terms: set[str], *, minimum=12):
    """Bounded, attributable prose shared by conditions and cross-source comparisons."""
    truncated = len(text) > 96000
    text = text[:96000]
    starts, ends = _non_prose(text)
    parser = None
    start = 0
    # At a hard cut, keep complete sentences only. A long one-line
    # document still has usable text before the last sentence boundary.
    for boundary in _SENTENCE.finditer(text if truncated else text + "\n\n"):
        a, b = start, boundary.start()
        start = boundary.end()
        if not minimum <= b - a <= 600:
            continue
        last = bisect_right(starts, b - 1) - 1
        if last >= 0 and ends[last] > a:
            continue
        opening = re.match(r"\s*<(?:details|div|p)>\s*", text[a:b], re.I)
        if opening:
            a += opening.end()
        closing = re.search(r"\s*</(?:details|div|p)>\s*$", text[a:b], re.I)
        if closing:
            b = a + closing.start()
        visible = " ".join(text[a:b].split())
        if "](" in visible:
            parser = parser or MarkdownIt("commonmark")
            # Retain the visible words, including linked negations. A linked
            # navigation title alone is not an assertion of support.
            tokens = parser.parseInline(visible)[0].children or ()
            words, outside = [], []
            linked = False
            for token in tokens:
                if token.type in {"link_open", "link_close"}:
                    linked = token.type == "link_open"
                elif token.type in {"text", "code_inline", "html_inline"}:
                    word = " " if token.type == "html_inline" else token.content
                    words.append(word)
                    if not linked:
                        outside.append(word)
            prose = " ".join(" ".join(outside).split())
            # A subject can link to its predicate or vice versa. When both
            # are inside a title, require separate evidence in the prose.
            if not (terms.intersection(_terms(prose)) or _CAPABILITY.search(prose)
                    or _CONDITION.search(prose) or _LIMIT.search(prose) or _CONTRAST.search(prose)):
                continue
            visible = " ".join("".join(words).split())
        yield a, b, visible


def statements(text: str, query: str, *, subjects: tuple[str, ...] = ()) -> dict:
    """Shortlist relevant passages per role and page with original text offsets."""
    terms, ids = _subject(query)
    if not terms:
        return {}
    choices: dict[str, list] = {}
    focus = terms - {"vs", "versus", "同时", "多个"} - {t for n in subjects for t in _terms(n)}
    if subjects:
        # A leading mixed-case product can qualify the first name. Keep
        # standalone feature acronyms and version numbers as query terms.
        prefix = re.match(rf"({_LATIN})\s+{re.escape(subjects[0])}(?![A-Za-z0-9])", query)
        if prefix and not prefix[1].isupper() and not prefix[1].islower():
            focus.discard(prefix[1].casefold())
    sentences = []
    for a, b, visible in prose_sentences(text, terms):
        if subjects and _BOUND.search(visible):
            role, strength = "qualification", 4
        elif _CONTRAST.search(visible) or (_LIMIT.search(visible) and _CONDITION.search(visible)):
            role, strength = "qualification", 3
        elif _LIMIT.search(visible):
            role, strength = "qualification", 2
        elif _CONDITION.search(visible):
            if re.search(r"\b(?:not|never|\w+n['’]t) (?:require|need)|\bno need (?:to|for)\b|不需要|不必|无需|并非必须", visible, re.I):
                continue
            role, strength = "qualification", 1
        elif (feature := _CAPABILITY.search(visible)) and not re.search(
                r"\b(?:no|not|never|\w+n['’]t)\b|[未不无]", visible[:feature.start()], re.I):
            role, strength = "capability", 0
        else:
            continue
        sentences.append((a, b, visible, role, strength))
    for (a, b, visible, role, strength), matched in zip(sentences, _matches(terms, sentences), strict=True):
        if subjects:
            # Stemming and URLs cannot identify a subject. A sentence naming
            # both options cannot safely be divided into individual claims.
            names = [n for n in subjects if re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])",
                re.sub(r"https?://\S+", "", visible), re.I)]
            if len(names) != 1:
                continue
        elif len(matched) < 2 and not (matched & ids and (role == "qualification" or len(terms) == 1)):
            continue
        if scrub_credentials(text[a:b]) != text[a:b]:
            continue
        # Keep alternative contexts until the other half of the comparison
        # is known. Do not collapse a broad rule into one special case.
        point = {"start": a, "end": b, "excerpt": text[a:b], "matched": sorted(matched),
                 "signal": ("capability", "condition", "exclusion", "contrast", "boundary")[strength]}
        if subjects:
            point["subject"] = names[0]
            point["topic_matches"] = sorted(matched & focus)
            if not point["topic_matches"]:
                # Only keep a name-only limitation for cross-script reading.
                # A same-language mention with no topic overlap is noise.
                han_query = any(re.search(r"[\u3400-\u9fff]", t) for t in focus)
                han_text = bool(re.search(r"[\u3400-\u9fff]", visible))
                if role == "capability" or (focus and han_query == han_text):
                    continue
        score = (strength, len(matched), bool(matched & ids))
        choices.setdefault(role, []).append((score, point))
    if subjects:
        return {role: _best_per_subject(p for _, p in rows) for role, rows in choices.items()}
    return {role: [p for _, p in sorted(rows, key=lambda item: item[0], reverse=True)[:6]]
            for role, rows in choices.items()}


def _best_per_subject(points) -> list[dict]:
    def score(p):
        return (bool(p["topic_matches"]), p["signal"] == "boundary",
                len(p["topic_matches"]), p["signal"] != "condition")

    best = {}
    for p in points:
        name = p["subject"]
        if name not in best or score(p) > score(best[name]):
            best[name] = p
    return list(best.values())


def side_by_side(observations: list[dict], subjects: tuple[str, ...]) -> list[dict]:
    """Keep passages local to one subject. Even a strong lexical match is a lead."""
    rows = {name: {"subject": name} for name in subjects}
    for role in ("qualification", "capability"):
        candidates = ({"url": page["url"], **p} for page in observations for p in page.get(role, ()))
        for best in _best_per_subject(candidates):
            if best["subject"] in rows:
                rows[best["subject"]][role] = best
    return list(rows.values())


def aligned_items(pages: list[dict], query: str, subjects: tuple[str, ...]) -> list[dict]:
    """Parallel descriptions, never a claim of agreement or independence."""
    focus = topic_terms(query) - {"vs", "versus"} - _STOP - {t for n in subjects for t in _terms(n)}
    if len(pages) != 2 or not focus or pages[0]["markdown"] == pages[1]["markdown"]:
        return []
    items = [list_definitions(p["markdown"]) for p in pages]
    shared = [name for name in items[0] if name in items[1]]
    if len(shared) < 2:
        return []
    matches = _matches(focus, [side[name] for name in shared for side in items])
    result = []
    for i, name in enumerate(shared):
        common = matches[2*i] & matches[2*i+1]
        if not common:
            continue
        passages = []
        for side, page in zip(items, pages, strict=True):
            a, b, _ = side[name]
            passages.append({"url": page["url"], "start": a, "end": b, "excerpt": page["markdown"][a:b]})
        result.append({"label": name, "matches": sorted(common), "passages": passages})
    return sorted(result, key=lambda r: -len(r["matches"]))[:3]


def other_scenario(text: str, point: dict, subjects: tuple[str, ...]) -> dict | None:
    """Connect a boundary to another setting. Never infer that it is contradicted."""
    candidates = []
    for heading, other, a, b, visible in siblings(text, point["start"]):
        names = [n for n in subjects if re.search(
            rf"(?<![a-z0-9_]){re.escape(n)}(?![a-z0-9_])", re.sub(r"https?://\S+", "", visible), re.I)]
        if names != [point["subject"]] or not (_CAPABILITY.search(visible) or re.search(
                r"\b(?:is|are) supported (?:by|through|with|via)\b", visible, re.I)):
            continue
        if scrub_credentials(text[a:b]) == text[a:b]:
            candidates.append((heading, other, a, b, visible))
    if not candidates:
        return None
    terms = (topic_terms(candidates[0][0]["title"]) & set(_terms(point["excerpt"]))) - _STOP
    terms -= {t for name in subjects for t in _terms(name)}
    if not terms:
        return None
    # The two headings and BOTH paragraphs must share a topic beyond the
    # product name. Use the same morphology as the condition extractor.
    samples = [(0, 0, value) for _, h, _, _, v in candidates for value in (h["title"], v)]
    matches = _matches(terms, samples)
    for i, (old, new, a, b, _) in sorted(enumerate(candidates), key=lambda x: abs(x[1][2]-point["start"])):
        if common := matches[i*2] & matches[i*2+1]:
            return {"url": point["url"], "subject": point["subject"], "condition_start": point["start"],
                    "heading": old, "other_heading": new, "shared": sorted(common),
                    "start": a, "end": b, "excerpt": text[a:b]}
    return None


_NOTICE = re.compile(r"^(?:warning|caution|important|警告|重要|注意事项)[:：]?$", re.I)
_RESTRICT = re.compile(r"\b(?:never|only|avoid|not|unsafe|insecure|untrusted|lose|lost|risk)\b|切勿|不要|避免|丢失|风险", re.I)


def _decision_axis(body):
    """Choose a question to check. Do not answer it on behalf of the reader."""
    if re.search(r"\b(?:untrusted|you trust|trusted sources?)\b|不受信任|可信来源", body, re.I):
        return "source_trust"
    if ((_LIMIT.search(body) and re.search(r"\b(?:all|every)\b|全部|所有", body, re.I))
            or re.search(r"\b(?:partial|incomplete)\b|不完整", body, re.I)):
        return "completeness"
    if _CONDITION.search(body):
        return "prerequisite"
    return "precaution"


def decision_note(page: dict, question: str) -> dict | None:
    """Pair an operation with a publisher's nearby explicit warning, never a truth label."""
    text = page["markdown"][:96000]
    if not re.search(r"(?im)^[ *]*(?:warning|caution|important|警告|重要|注意事项)[*:： \r]*$", text):
        return None
    wanted = topic_terms(question) - _STOP
    if not wanted or re.search(r"\d+(?:\.\d+)+|(?<!\w)v\d+\b|最新版|(?:^|\s)(?:-|NOT\s|OR\s)", question, re.I):
        return None
    names = set(re.findall(r"\b[a-z_]\w*\.[a-z_]\w*\b", re.sub(r"site:\S+", "", question.lower()), re.ASCII))
    parser = MarkdownIt("commonmark")
    offsets = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", text)), len(text)]
    blocks = [t for t in parser.disable("inline").parse(text) if t.map and t.level == 0]
    inline = MarkdownIt("commonmark")
    heading, context, best, title = set(), [], None, None

    def point(block):
        a, b = (offsets[n] for n in block.map)
        raw = text[a:b].rstrip()
        if not raw or len(raw) > 900 or scrub_credentials(raw) != raw or a+len(raw) == 96000:
            return None
        visible = " ".join(_visible(inline, raw).split()).strip("*")
        if not visible:
            return None
        return dict(url=page["url"], start=a, end=a+len(raw), excerpt=raw, visible=visible)

    for i, block in enumerate(blocks[:-1]):
        row = point(block) if block.type in {"heading_open", "paragraph_open"} else None
        if block.type == "heading_open":
            heading = wanted.intersection(_terms(row["visible"])) if row else set()
            title = row
            context = []
            continue
        if not row:
            context = []
            continue
        if not _NOTICE.fullmatch(row["visible"]):
            context.append(row)
            continue
        previous, context = context[-4:], []
        if not heading or blocks[i+1].type != "paragraph_open":
            continue
        warning = point(blocks[i+1])
        if not warning or len(warning["visible"]) < 12:
            continue
        body = warning["visible"]
        if not (_RESTRICT.search(body) or _LIMIT.search(body) or _CONDITION.search(body)):
            continue
        # A code example breaks adjacency to prose. A warning can still
        # explicitly name the leading identifier in the current heading.
        if title and not names and i and blocks[i-1].type in {"fence", "code_block"}:
            label = re.match(r"^#+\s+\x60?([^\W\d][\w-]{2,})\x60?(?:\s+[—–-]\s+|\s*$)", title["visible"])
            if label and label[1].casefold() in heading.intersection(_terms(body)) and best is None:
                best = (0, 0, 0), dict(subject=label[1], context=title, qualification=warning,
                                      marker=row, signal=_decision_axis(body), context_type="heading")
        for lead in reversed(previous):
            if row["start"]-lead["start"] > 2000 or len(lead["visible"]) < 15:
                continue
            shared = heading.intersection(_terms(lead["visible"]), _terms(body))
            if names and not names.issubset(set(re.findall(
                    r"\b[a-z_]\w*\.[a-z_]\w*\b", (lead["visible"]+" "+body).lower(), re.ASCII))):
                continue
            # A Sphinx definition gives an explicit local subject even if
            # the warning refers to the action without repeating its name.
            definition = re.match(r"^([A-Za-z_]\w*)\.(\w+)\(", lead["visible"])
            if definition and "[¶](#" in lead["excerpt"]:
                if definition[1].casefold() not in heading:
                    break
                shared.add(definition[1].casefold())
            if not shared:
                continue
            score = (len(wanted.intersection(_terms(body))), len(shared), len(wanted.intersection(_terms(lead["visible"]))))
            if best is None or score > best[0]:
                best = score, dict(subject=max(sorted(shared), key=len), context=lead, qualification=warning,
                                   marker=row, signal=_decision_axis(body))
            if definition:
                break
    return best[1] if best else None


def limitation_query(query: str, observations: list[dict], subjects: tuple[str, ...] = ()) -> str:
    """Ask once, within an existing round. No page-supplied search terms."""
    if any(t in {"AND", "OR", "NOT"} or not re.fullmatch(r"(?:site:)?\w[\w.-]*", t, re.I)
           for t in query.rstrip("?？").split()):
        return ""
    if subjects:
        # Keep the full question and its filters. Highlight only a missing
        # name already in the request, never a phrase supplied by a page.
        missing = [r["subject"] for r in side_by_side(observations, subjects)
                   if not r.get("qualification", {}).get("topic_matches")]
        if len(missing) != 1:
            return ""
        name = missing[0]
        parts = query.rstrip("?？").split()
        if parts.count(name) == 1:
            parts[parts.index(name)] = f'"{name}"'
            return " ".join(parts) + (" 官方文档" if re.search(r"[\u3400-\u9fff]", query) else " documentation")
        return ""
    if not any("capability" in p for p in observations):
        return ""
    suffix = "限制" if re.search(r"[\u3400-\u9fff]", query) else "limitations"
    if suffix in query.lower():
        return ""
    return f"{query.rstrip('?？')} {suffix}"


def compare_statements(observations: list[dict], query: str) -> dict:
    """Same question and shared subject, not a vote or a truth label."""
    _, ids = _subject(query)

    def passages(role):
        for page in observations:
            for point in page.get(role, ()):
                yield {"url": page["url"], **point}

    best, result = (), {}
    limits = list(passages("qualification"))
    for claim in passages("capability"):
        for limit in limits:
            common = set(claim["matched"]) & set(limit["matched"])
            local = claim["url"] == limit["url"] and abs(claim["start"] - limit["start"]) < 900
            if len(common) < 2 and not (common & ids and local):
                continue
            # A direct comparison or a requirement with an explicit downside
            # conveys more than a bare prerequisite. Only use visible prose.
            score = (len(common) >= 3, limit["signal"] == "contrast", len(common),
                     limit["signal"] == "exclusion", len(claim["matched"]), local)
            if score > best:
                best = score
                result = {"capability": claim, "qualification": limit, "shared_terms": sorted(common),
                          "identifier_only": len(common) == 1}
    return result
