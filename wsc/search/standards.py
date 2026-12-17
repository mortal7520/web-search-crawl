"""Locate a single, explicitly numbered section in an RFC Editor text edition."""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from http import HTTPStatus

from wsc.kernel.net_guard import scrub_credentials

_NUMBER = r"[1-9][0-9]{0,4}(?:\.[0-9]{1,4}){0,7}"
_REQUEST = re.compile(rf"RFC[ -]?([1-9][0-9]{{0,4}})\s*(?:§\s*|section\s+|第\s*)({_NUMBER})(?:\s*节)?"
                      r"(?=\s|[?？。,:，：]|$)", re.I | re.ASCII)
_HEADING = re.compile(rf"^({_NUMBER}|Appendix [A-Z](?:\.[0-9]+)*)\.[ \t]+(\S[^\r\n]*)", re.M)
REGISTRY = "https://www.iana.org/assignments/http-status-codes/http-status-codes-1.csv"


def text_edition(query, hits):
    """Prefer an RFC Editor text edition over sibling formats, never a page-supplied host."""
    if not re.fullmatch(r"[\w ?？]+", query) or re.search(r"(?i)\b(?:pdf|html|not|or|and)\b|不要|排除|除了", query):
        return hits
    ids = re.findall(r"(?i)\bRFC[ ]?([1-9][0-9]{0,4})\b", query)
    if len(ids) != 1:
        return hits
    root = f"https://www.rfc-editor.org/rfc/rfc{ids[0]}"
    formats = {root + ext for ext in ("", ".html", ".pdf", ".txt")}
    matching = [hit for hit in hits if hit.get("url") in formats]
    if not matching:
        return hits
    first = matching[0]
    return [dict(url=root + ".txt", source="firstparty:rfc", edition_of=first["url"]),
            *(hit for hit in hits if hit.get("url") not in formats),
            *(hit for hit in matching if hit["url"] != root + ".txt")]


def status_hint(query):
    """Use the local HTTP vocabulary for routing only. Never search the registry with user text."""
    if (len(query) > 300 or not re.search(r"(?i)(?<![a-z])https?(?![a-z])|网页|服务器|响应|状态码|接口|浏览器", query)
            or re.search(r'(?i:RFC)|://|:\S|["“”]|(?:^|\s)-|\b(?:OR|NOT|AND)\b|比较|区别|对比', query)):
        return None
    codes = set(re.findall(r"(?<![0-9])([1-5][0-9]{2})(?![0-9])", query))
    if codes and not re.search(r"(?i)(?:https?|status|状态码|响应码|错误码)\s*[:：]?\s*[1-5][0-9]{2}(?![.\d])", query):
        return None
    labels = {str(item.value) for item in HTTPStatus if " " in item.phrase and re.search(
        r"(?<![a-z0-9])" + re.escape(item.phrase) + r"(?![a-z0-9])", query, re.I)}
    found = codes | labels
    return next(iter(found)) if len(found) == 1 else None


def resolve_status(page, code):
    """Accept only a unique IANA row and a numeric RFC reference, never a URL from a cell."""
    text = page["markdown"]
    if len(text) > 65536 or not text.startswith("Value,Description,Reference"):
        return None
    rows = list(re.finditer(rf"^{code},[^\r\n]*", text, re.M))
    if len(rows) != 1:
        return None
    row, = rows
    try:
        _, label, ref = next(csv.reader([row[0]], strict=True))
    except (ValueError, csv.Error):
        return None
    m = re.fullmatch(rf"\[RFC ([1-9][0-9]{{0,4}})(?:, Section ({_NUMBER}))?\]", ref)
    if not m or not re.fullmatch(r"[A-Za-z][A-Za-z -]{1,72}", label):
        return None
    proof = dict(url=REGISTRY, start=row.start(), end=row.end(), excerpt=row[0],
                 archive_ref=page.get("body_sha") or page["meta"].get("archive_ref", ""))
    return Standard(m[1], m[2] or "", code, label), proof


@dataclass(frozen=True)
class Standard:
    number: str
    section: str
    code: str = ""
    label: str = ""

    @property
    def url(self):
        return f"https://www.rfc-editor.org/rfc/rfc{self.number}.txt"

    def locate(self, text):
        header = re.search(r"^Request for Comments:[ \t]+([0-9]+)\b", text[:1024], re.M)
        if not header or header[1] != self.number:
            return {"error": "unverified_document"}
        headings = list(_HEADING.finditer(text))
        matches = [m for m in headings if not self.section or m[1] == self.section]
        if self.code:
            title = re.compile(rf"(?:The )?{self.code} (?:{re.escape(self.label)}|\({re.escape(self.label)}\))(?: Status Code)?", re.I)
            matches = [m for m in matches if title.fullmatch(m[2].strip())]
            # A top-level definition may be repeated in Security Considerations.
            roots = [m for m in matches if "." not in m[1]]
            if roots:
                matches = roots
        if len(matches) != 1:
            return {"error": "unverified_section"}
        heading, = matches
        start = heading.start()
        end = next((m.start() for m in headings if m.start() > start and
                    not m[1].startswith(heading[1] + ".")), len(text))
        body = text[heading.end():end].rstrip()
        if not body.strip():
            return {"error": "empty_section"}
        end = heading.end() + len(body)
        # Never silently present the start of a long section as all its conditions.
        finish = end
        if end - start > 3600:
            finish = text.rfind("\n\n", heading.end(), start + 3600)
            if finish <= heading.end() or not text[heading.end():finish].strip():
                return {"error": "section_too_long"}
        excerpt = text[start:finish]
        if scrub_credentials(excerpt) != excerpt:
            return {"error": "redacted_section"}
        return {"start": start, "end": finish, "excerpt": excerpt, "partial": finish < end,
                "section": [{"title": heading[0], "start": start, "end": end}]}


def requested_section(query):
    match = _REQUEST.match(query)
    if not match:
        return None
    tail = query[match.end():]
    if re.search(r"(?i)RFC|§|section\s+\d|第\s*\d|\d+\.\d+|:\S|[\"“”]|(?:^|\s)-|\b(?:AND|OR|NOT)\b", tail):
        return None
    return Standard(*match.groups())
