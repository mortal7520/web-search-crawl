"""Locate a single, explicitly numbered section in an RFC Editor text edition."""
from __future__ import annotations

import re
from dataclasses import dataclass

from wsc.kernel.net_guard import scrub_credentials

_NUMBER = r"[1-9][0-9]{0,4}(?:\.[0-9]{1,4}){0,7}"
_REQUEST = re.compile(rf"RFC[ -]?([1-9][0-9]{{0,4}})\s*(?:§\s*|section\s+|第\s*)({_NUMBER})(?:\s*节)?"
                      r"(?=\s|[?？。,:，：]|$)", re.I | re.ASCII)
_HEADING = re.compile(rf"^({_NUMBER}|Appendix [A-Z](?:\.[0-9]+)*)\.[ \t]+(\S[^\r\n]*)", re.M)


@dataclass(frozen=True)
class Standard:
    number: str
    section: str

    @property
    def url(self):
        return f"https://www.rfc-editor.org/rfc/rfc{self.number}.txt"

    def locate(self, text):
        header = re.search(r"^Request for Comments:[ \t]+([0-9]+)\b", text[:1024], re.M)
        if not header or header[1] != self.number:
            return {"error": "unverified_document"}
        headings = list(_HEADING.finditer(text))
        matches = [m for m in headings if m[1] == self.section]
        if len(matches) != 1:
            return {"error": "unverified_section"}
        heading, = matches
        start = heading.start()
        end = next((m.start() for m in headings if m.start() > start and
                    not m[1].startswith(self.section + ".")), len(text))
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
