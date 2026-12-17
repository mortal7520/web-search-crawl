"""Bounded, text-layer-only PDF passage lookup in a dedicated PDFium process."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from contextlib import closing
from typing import Any

_MAX_PAGES = 50
_MAX_HITS = 8

# Reading paths are structural clues, never a claim that a passage is correct.
_SECTION = re.compile(r"(?P<number>\d{1,3}(?:\.\d{1,3}){0,5})\.?[ \t]+(?P<name>.+)")
_TASK = re.compile(r"(?:Task|Example|Definition|任务|示例|定义)\s*#?\d{1,3}\s*[:：]\s*", re.I)
_FIGURE = re.compile(r"(?im)^(?:Fig\.|Figure|Table|图|表)[ \t]*\d{1,3}\s*[:：.]")
_PROCEDURE = re.compile(r"\b(?:procedure|algorithm|protocol)\b|操作步骤|具体流程", re.I)


def _reading_cues(raw, start, end, lo, hi):
    """Only report indicators inside the excerpt. Never parse rendered Markdown back into offsets."""
    a = raw.rfind("\n", lo, start) + 1
    b = raw.find("\n", end, hi)
    if (not a and lo) or (b == -1 and hi < len(raw)):
        return
    b = b if b != -1 else hi
    line = raw[a:b].rstrip()
    if "\n" in line or len(line) > 160 or re.search(r"\.{3,}|…{2,}", line):
        return
    prefix = raw[a:start].strip()
    section = _SECTION.fullmatch(line.lstrip())
    if section and section["name"].strip() == raw[start:end]:
        yield "section", a, a + len(line), section["number"]
    if _TASK.fullmatch(prefix):
        yield "task", a, end, prefix.rstrip(":：")
    if not prefix and (method := _PROCEDURE.search(line)):
        # A run-in heading can be followed by prose on the same extracted line.
        if method.start() < 90 and not re.search(r"[.!?。！？]", line[:method.start()]):
            yield "procedure", a, a + method.end(), method[0]
    if caption := _FIGURE.search(raw, end, min(end + 120, hi)):
        # Require adjacent contrasting labels, not merely a figure elsewhere on the page.
        following = raw[b:caption.start()].strip().splitlines()
        if (len(following) == 1 and len(prefix) >= 3 and len(prefix) < 50
                and following[0].startswith(prefix) and following[0].strip() != line.strip()):
            yield "comparison", caption.start(), caption.end(), caption[0].rstrip(".:：")


def _phrase(query: str) -> re.Pattern[str]:
    """Keep case and punctuation. Tolerate whitespace and discretionary word breaks."""
    if not query.strip() or len(query) > 256:
        raise ValueError("expected 1–256 characters")
    words = []
    for word in query.split():
        parts = []
        for i, char in enumerate(word):
            if i and char.isalpha() and word[i - 1].isalpha():
                parts.append(r"[\x02\u00ad]?")
            parts.append(re.escape(char))
        words.append("".join(parts))
    return re.compile(r"\s+".join(words))


def locate(doc: Any, query: str, page: int | None, column: str) -> dict[str, Any]:
    """One-based page numbers. Offsets refer to the original bounded text, not PDF glyphs."""
    total = len(doc)
    if page is not None and not 1 <= page <= total:
        return {"ok": False, "error": "page_out_of_range", "total_pages": total}
    pattern = _phrase(query)
    pages = [page] if page is not None else range(1, min(total, _MAX_PAGES) + 1)
    hits, snippets, empty = [], [], []
    paths = {}
    capped = False
    processed = 0
    for number in pages:
        with closing(doc[number - 1]) as sheet, closing(sheet.get_textpage()) as text:
            bounds = {}
            if column != "full":
                left, _, right, _ = sheet.get_bbox()
                bounds["right" if column == "left" else "left"] = (left + right) / 2
            raw = text.get_text_bounded(**bounds)
        processed += 1
        if not raw.strip():
            empty.append(number)
            continue
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        for match in pattern.finditer(raw):
            if len(hits) == _MAX_HITS:
                capped = True
                break
            start, end = match.span()
            # Avoid an unbounded excerpt if an unusual text layer inserts
            # thousands of spaces between words.
            lo, hi = max(0, start - 96), min(len(raw), end + 384)
            if end - start > 1024:
                return {"ok": False, "error": "excessive_match_span", "page": number}
            header = f"<!-- Page {number} ({column}) -->\n"
            excerpt = raw[lo:hi]
            # Keep the projection and the original coordinate system distinct.
            # No downstream parser has to guess where page markers end.
            rendered = sum(len(s) + 2 for s in snippets) + len(header)
            hits.append({"page": number, "column": column, "start": start, "end": end,
                         "rendered_start": rendered, "rendered_end": rendered + len(excerpt),
                         "excerpt_sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
                         "excerpt_start": lo, "excerpt_end": hi, "text_sha256": digest})
            snippets.append(header + excerpt)
            for role, a, b, marker in _reading_cues(raw, start, end, lo, hi):
                paths.setdefault(role, []).append(dict(match=len(hits)-1, start=a, end=b, marker=marker))
        if capped:
            break

    md = "\n\n".join(snippets)
    result = {"ok": bool(hits), "matches": hits, "markdown": md, "chars": len(md),
              "total_pages": total, "processed_pages": processed, "empty_pages": empty,
              "truncated": capped or (page is None and processed < total)}
    if not hits:
        result["error"] = "no_extractable_text" if len(empty) == processed else "no_match_in_scanned_text"
    if len(hits) > 1 and not result["truncated"]:
        unique = {role: rows[0] for role, rows in paths.items() if len(rows) == 1}
        if unique:
            result["reading"] = unique
    return result


if __name__ == "__main__":
    try:
        import pypdfium2 as pdfium
    except ImportError:
        response = {"ok": False, "error": "pypdfium2_unavailable: install the ocr extra"}
    else:
        try:
            path, query, page, column = json.load(sys.stdin.buffer)
            with closing(pdfium.PdfDocument(path)) as document:
                response = locate(document, query, page, column)
        except Exception as exc:
            response = {"ok": False, "error": f"pdf_text_read_failed: {type(exc).__name__}"}
    print(json.dumps(response))
