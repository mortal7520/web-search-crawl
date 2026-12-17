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
            hits.append({"page": number, "column": column, "start": start, "end": end,
                         "excerpt_start": lo, "excerpt_end": hi, "text_sha256": digest})
            snippets.append(f"<!-- Page {number} ({column}) -->\n{raw[lo:hi]}")
        if capped:
            break

    md = "\n\n".join(snippets)
    result = {"ok": bool(hits), "matches": hits, "markdown": md, "chars": len(md),
              "total_pages": total, "processed_pages": processed, "empty_pages": empty,
              "truncated": capped or (page is None and processed < total)}
    if not hits:
        result["error"] = "no_extractable_text" if len(empty) == processed else "no_match_in_scanned_text"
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
