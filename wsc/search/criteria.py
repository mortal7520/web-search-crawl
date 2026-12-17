"""Positive, fully consumed requests and explicit checks against source fields."""
from __future__ import annotations

import re

_ACTION = r"(?:请)?(?:帮我|给我)?(?:我要|我想找|只要|找一下|找|查找|查询|查|看)?\s*"
_NUMBER = r"[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}"
_EDITION = r"[1-9][0-9]*"


def literal_spans(assessment, *, include_candidates=False):
    """Group conditions by the exact source span that supports them."""
    spans = {}
    for check in assessment.get("checks", ()):
        if check["kind"] != "literal" or (not include_candidates and check["state"] != "observed"):
            continue
        for point in check["points"]:
            key = point["url"], point["start"], point["end"]
            spans.setdefault(key, (point, []))[1].append(check["term"])
    return spans.values()


_QUOTED = r'“[^\r\n“”]*”|"[^\r\n"]*"'
_CONTROL = r"(?:请)?(?:帮我)?"
_DOMAIN = r"[\w.-]+\.[\w-]+"
_BODY = r"(?:正文|同一页)(?:中|里|内)?(?:必须|需要|要|得)(?:同时)?(?:包含|出现|有)"
_DIGITS = "零一二三四五六七八九十"


def _clauses(text: str):
    """Keep separators on topical clauses and never interpret controls inside quotes."""
    start, sep = 0, ""
    for token in re.finditer(rf'{_QUOTED}|[,，;；]', text):
        if token[0][0] in '“"':
            continue
        yield sep, text[start:token.start()]
        start, sep = token.end(), token[0]
    yield sep, text[start:]


def request_limits(text: str) -> tuple[str, str, int | None, tuple[str, ...]]:
    """Consume whole controls in any order. Preserve all other query text."""
    host, ceiling, terms, topic = "", None, (), ""
    for sep, raw in _clauses(text):
        clause = raw.strip()
        budget = re.match(rf"{_CONTROL}(?:总共|一共)?最多(?:读取|读|看|浏览)\s*", clause)
        if budget and "页" in clause:
            value = re.fullmatch(rf"([0-9]{{1,6}}|[{_DIGITS}两])\s*页[。.]?", clause[budget.end():])
            if not value or ceiling is not None:
                raise ValueError("invalid_read_limit")
            n = value[1].replace("两", "二")
            ceiling = int(n) if n.isdecimal() else _DIGITS.index(n)
            continue
        prefix = re.match(rf"{_CONTROL}只在\s*({_DOMAIN}?)\s*(?:搜索|查询|查找|查|找|搜)(?:一下)?[：:\s]*", clause)
        domain = re.fullmatch(rf"{_CONTROL}(?:只看|只查|只搜|仅限|只在)\s*({_DOMAIN})[。.]?", clause)
        if prefix or domain:
            if host:
                raise ValueError("invalid_site_scope")
            host = (prefix or domain)[1].lower()
            if not prefix:
                continue
            raw = clause[prefix.end():]
            clause = raw.strip()
        elif re.match(rf"{_CONTROL}(?:只在|只看|只查|只搜|仅限)\s*(?:(?i:https?)://|[\w-]+\.)", clause):
            raise ValueError("invalid_site_scope")
        body = re.match(rf"{_BODY}\s*", clause)
        if body:
            content = clause[body.end():]
            if terms or not re.fullmatch(rf'(?:{_QUOTED})(?:\s*[和与、]\s*(?:{_QUOTED})){{0,7}}[。.]?', content):
                raise ValueError("invalid_body_requirement")
            words = [t[1:-1] for t in re.findall(_QUOTED, content)]
            if any(not word.strip() or len(word) > 128 for word in words):
                raise ValueError("invalid_body_requirement")
            terms = tuple(dict.fromkeys(words))
            continue
        if terms and topic.strip():
            raise ValueError("invalid_body_requirement")
        topic += (sep if topic else "") + raw
    topic = topic.strip()
    if host and re.search(r"(?i)(?:^|[\s,，;；])site:", topic):
        raise ValueError("invalid_site_scope")
    if not topic:
        if terms:
            raise ValueError("invalid_body_requirement")
        raise ValueError("invalid_read_limit")
    return topic, host, ceiling, terms


def version_request(text: str) -> str:
    """Only one pinned version, no search operators or dropped qualifiers."""
    bare = re.fullmatch(rf"({_NUMBER}v{_EDITION})", text, re.I | re.ASCII)
    if bare:
        return bare[1].lower()
    match = re.fullmatch(
        _ACTION + rf"arxiv\s*[:：]?\s*({_NUMBER})\s*(?:v({_EDITION})|(?:的\s*)?第\s*({_EDITION})\s*版)"
        r"(?:\s*的?\s*(?:原文|摘要|论文|链接))?[。？]?", text, re.I)
    return match[1] + "v" + (match[2] or match[3]) if match else ""


# Keep historical import paths without loading the optional catalogue for every query.
def work_request(text: str) -> dict[str, str]:
    from wsc.search.catalogue import work_request as parse
    return parse(text)


def _year(value: str) -> str:
    from wsc.search.catalogue import _year as parse
    return parse(value)


def evaluate(row: dict, terms: dict, artists: set[str], key) -> None:
    from wsc.search.catalogue import evaluate as check
    check(row, terms, artists, key)
