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


def request_limits(text: str) -> tuple[str, str, int | None, tuple[str, ...]]:
    """Separate explicit controls from the user's topic. Never guess a domain or a budget."""
    host, ceiling = "", None
    budget = re.search(r"[,，;；]\s*(?:总共|一共)?最多(?:读取|读)\s*([0-9]{1,6})\s*页[。.]?$", text)
    if budget:
        ceiling = int(budget[1])
        text = text[:budget.start()].strip()
    # Do not interpret a quoted example, URL path, or a list as a single host.
    prefix = re.match(r"^(?:请)?(?:帮我)?只在\s*([\w.-]+\.[\w-]+?)\s*(?:搜索|查询|查找|查|找|搜)(?:一下)?[：:\s]*", text)
    if prefix:
        host = prefix[1].lower()
        text = text[prefix.end():].strip()
        if re.search(r"(?i)(?:^|\s)site:", text):
            raise ValueError("invalid_site_scope")
    elif re.match(r"^(?:请)?(?:帮我)?只在\s*(?:(?i:https?)://|[\w-]+\.)", text):
        raise ValueError("invalid_site_scope")
    if not text or re.search(r"[,，;；]\s*(?:总共|一共)?最多(?:读取|读)\s*[^,，;；]*页[。.]?$", text):
        raise ValueError("invalid_read_limit")
    topic, *clauses = re.split(r"[,，;；]\s*正文必须包含\s*", text)
    terms = ()
    if clauses:
        quoted = r'“[^\r\n“”"]{1,128}”|"[^\r\n“”"]{1,128}"'
        if (not topic.strip() or len(clauses) != 1
                or not re.fullmatch(rf'(?:{quoted})(?:\s*[和与、]\s*(?:{quoted})){{0,7}}[。.]?', clauses[0])):
            raise ValueError("invalid_body_requirement")
        terms = tuple(dict.fromkeys(t[1:-1] for t in re.findall(quoted, clauses[0])))
        if any(not term.strip() for term in terms):
            raise ValueError("invalid_body_requirement")
    return topic.strip(), host, ceiling, terms


def version_request(text: str) -> str:
    """Only one pinned version, no search operators or dropped qualifiers."""
    bare = re.fullmatch(rf"({_NUMBER}v{_EDITION})", text, re.I | re.ASCII)
    if bare:
        return bare[1].lower()
    match = re.fullmatch(
        _ACTION + rf"arxiv\s*[:：]?\s*({_NUMBER})\s*(?:v({_EDITION})|(?:的\s*)?第\s*({_EDITION})\s*版)"
        r"(?:\s*的?\s*(?:原文|摘要|论文|链接))?[。？]?", text, re.I)
    return match[1] + "v" + (match[2] or match[3]) if match else ""


def work_request(text: str) -> dict[str, str]:
    """Reject partial interpretations. Multiple or unknown constraints stay on the ordinary web path."""
    if len(text) > 160 or "《" not in text or re.search(r"不要|排除|不是|除了|\b(?:AND|OR|NOT)\b", text, re.I | re.ASCII):
        return {}
    match = re.fullmatch(_ACTION + r"(?:([\w '’·]+?)(?:画的|创作的))?"
                         r"《([\w '’·-]{1,96})》([^《》]*)", text.rstrip("。？"))
    if not match or not match[2].strip():
        return {}
    terms = {"title": match[2].strip()}
    if match[1]:
        if not match[1].strip():
            return {}
        terms["artist"] = match[1].strip()
    for part in re.split(r"[,，、；;]", match[3]):
        if not part.strip():
            continue
        part = part.strip().removeprefix("只要").strip()
        if m := re.fullmatch(r"(?:作者|画家)(?:是|为|[:：])?\s*([\w '’·]+)", part):
            key, value = "artist", m[1].strip()
        elif m := re.fullmatch(r"([1-9][0-9]{3})年(?:创作)?", part):
            key, value = "year", m[1]
        elif part in ("油画", "版画", "绘画", "素描", "石版画", "摄影"):
            key, value = "medium", part
        else:
            return {}
        if key in terms or not value:
            return {}
        terms[key] = value
    return terms


def _year(value: str) -> str:
    # A signing date and a creation date need not agree.
    date = value.split("; signed ")[0].strip()
    match = re.fullmatch(r"(?:(?:[^\W\d_]+(?:[ '-][^\W\d_]+)*, )?"
                         r"(?:January|February|March|April|May|June|July|August|September|"
                         r"October|November|December) )?([0-9]{4})", date, re.I)
    return match[1] if match else ""


def _medium(row: dict, expected: str) -> str:
    kind = row["classification"]
    material = row.get("medium", "").casefold()
    if expected == "油画":
        if kind in {"Print", "Drawing", "Photograph"}:
            return "conflict"
        if kind == "Painting" and re.match(r"oil on\b", material):
            return "match"
        return "unknown"
    if expected == "石版画":
        return "match" if material == "lithograph" else "conflict" if kind == "Painting" else "unknown"
    types = {"绘画": "Painting", "版画": "Print", "素描": "Drawing", "摄影": "Photograph"}
    if kind not in types.values():
        return "unknown"
    return "match" if kind == types[expected] else "conflict"


def evaluate(row: dict, terms: dict, artists: set[str], key) -> None:
    checks = {}
    if "artist" in terms:
        name = key(row["artist"])
        if not name or not artists:
            checks["artist"] = "unknown"
        else:
            checks["artist"] = "match" if name in artists else "conflict"
    if "year" in terms:
        year = _year(row["date"])
        checks["year"] = ("unknown" if not year else "match" if year == terms["year"] else "conflict")
    if "medium" in terms:
        checks["medium"] = _medium(row, terms["medium"])
    row["checks"] = checks
    values = checks.values()
    row["verdict"] = "conflict" if "conflict" in values else "unknown" if "unknown" in values else "match"
