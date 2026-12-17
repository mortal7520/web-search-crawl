"""Find stated capabilities and qualifications. Never infer logical contradiction."""
from __future__ import annotations

import re

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.brief import _terms

# Only explicit language qualifies. In particular "does not block" can be an
# advantage. Negation alone does not tell us whether a claim is challenged.
_LIMIT = re.compile(
    r"\b(?:(?:do|does|did|will) not (?:work|support|apply|allow|run|accept|include)"
    r"|cannot|can't|unsupported|not (?:available|supported|compatible|allowed|suitable)"
    r"|only (?:works?|supports?|available|applies)|incompatible|must not)\b"
    r"|不支持|无法|不能|不可用|不适用|不兼容|仅支持|仅适用于|不得|只能", re.I)
_CONDITION = re.compile(r"\b(?:requires?|must|unless|except when|only if)\b|必须|需要|除非|仅当", re.I)
_CAPABILITY = re.compile(
    r"\b(?:supports?|provides?|allows?|enables?|works? (?:with|on)|can (?:be|run|use|handle|read|write))\b"
    r"|支持|能够|可用于|可以|允许|提供", re.I)
_STOP = set("the and for with from has have does can are how what this that only supports support "
            "work works use using will you limitations 支持 可以 能否 是否 什么 如何 使用".split())
_SENTENCE = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])|\n[ \t]*\n")


def _subject(query: str) -> tuple[set[str], set[str]]:
    plain = re.sub(r"(?:^|\s)site:\S+", " ", query[:512], flags=re.I)
    terms = set(_terms(plain)) - _STOP
    ids = {token.casefold() for token in re.findall(r"\b[A-Za-z][A-Za-z0-9]{2,}\b", plain)
           if token.isupper() or any(c.isdigit() for c in token) or re.search("[a-z][A-Z]", token)}
    return terms, ids & terms


def statements(text: str, query: str) -> dict:
    """Keep one relevant passage per role and page, with original text offsets."""
    terms, ids = _subject(query)
    if not terms:
        return {}
    best = {}
    scores = {}
    start = 0
    for boundary in _SENTENCE.finditer(text + "\n\n"):
        a, b = start, boundary.start()
        start = boundary.end()
        if not 12 <= b - a <= 600:
            continue
        raw = text[a:b]
        if _LIMIT.search(raw):
            role, strength = "qualification", 2
        elif _CONDITION.search(raw):
            role, strength = "qualification", 1
        elif (feature := _CAPABILITY.search(raw)) and not re.search(
                r"\b(?:no|not|never)\b|[未不无]", raw[:feature.start()], re.I):
            role, strength = "capability", 0
        else:
            continue
        matched = terms.intersection(_terms(raw))
        if len(matched) < 2 and not matched.intersection(ids):
            continue
        score = (bool(matched & ids), strength, len(matched))
        if score <= scores.get(role, ()) or scrub_credentials(raw) != raw:
            continue
        scores[role] = score
        best[role] = {"start": a, "end": b, "excerpt": raw, "matched": sorted(matched)}
    return best


def limitation_query(query: str, observations: list[dict]) -> str:
    """Ask once, within an existing round. No page-supplied search terms."""
    if not any("capability" in p for p in observations):
        return ""
    if any(t in {"AND", "OR", "NOT"} or not re.fullmatch(r"(?:site:)?\w[\w.-]*", t, re.I)
           for t in query.split()):
        return ""
    suffix = "限制" if re.search(r"[\u3400-\u9fff]", query) else "limitations"
    if suffix in query.lower():
        return ""
    return f"{query} {suffix}"


def compare_statements(observations: list[dict], query: str) -> dict:
    """Same question and shared subject, not a vote or a truth label."""
    _, ids = _subject(query)
    pairs = []
    for left in observations:
        if not (claim := left.get("capability")):
            continue
        for right in observations:
            if not (limit := right.get("qualification")):
                continue
            common = set(claim["matched"]) & set(limit["matched"])
            if not (common & ids) and len(common) < 2:
                continue
            score = (bool(common & ids), bool(_LIMIT.search(limit["excerpt"])),
                     len(common), len(claim["matched"]), len(limit["matched"]))
            pairs.append((score, {"capability": {"url": left["url"], **claim},
                                  "qualification": {"url": right["url"], **limit},
                                  "shared_terms": sorted(common)}))
    return max(pairs, key=lambda item: item[0])[1] if pairs else {}
