"""Evidence about the retrieved text, never a vote count or a claim of authorship."""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from itertools import combinations, islice

from wsc.kernel.net_guard import scrub_credentials

# Preserve case, punctuation, digits and negation. Align Han characters without
# a dictionary. Only whitespace BETWEEN tokens is ignored for local alignment.
_TOKEN = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+|\S")
_MAX_TEXTS = 8
_MAX_TOKENS = 1800


def _sample(text: str) -> tuple[list, bool]:
    matches = list(islice(_TOKEN.finditer(text), _MAX_TOKENS + 1))
    return matches[:_MAX_TOKENS], len(matches) > _MAX_TOKENS


def _span(tokens: list, start: int, end: int) -> tuple[int, int]:
    pos = tokens[start].start() if start < len(tokens) else tokens[-1].end()
    return pos, tokens[end - 1].end() if end > start else pos


def _align(left: list, right: list, terms: list[str]) -> dict | None:
    """Point to one shared stretch and one nearby difference. Never merge by similarity."""
    if not left or not right:
        return None
    seq = SequenceMatcher(None, [m[0] for m in left], [m[0] for m in right])
    block = max(seq.get_matching_blocks(), key=lambda b: b.size)
    a, b, n = block
    if n < 12:
        return None
    common = "".join(m[0] for m in left[a:a + n])
    if sum(c.isalnum() for c in common) < 48 or len(set(common)) < 12:
        return None
    item = {"shared": [_span(left, a, a+n), _span(right, b, b+n)]}
    # Prefer changes surrounded by common text. A new header/footer alone
    # does not establish a revision. Offsets refer to the unmodified extract.
    best = None
    for tag, i, j, k, l in seq.get_opcodes():
        if tag == "equal" or not i or not k or j == len(left) or l == len(right):
            continue
        if max(j-i, l-k) > 48:
            continue
        spans = [_span(left, i, j), _span(right, k, l)]
        contexts = []
        for tokens, (start, end) in zip((left, right), spans, strict=True):
            text = tokens[0].string
            contexts.append(text[max(0, start-32):min(end+32, start+96)])
        local = " ".join(contexts).casefold()
        score = (sum(term in local for term in terms), tag == "replace", -(j-i+l-k))
        if best is None or score > best:
            best = score
            item["difference"] = spans
    return item


def compare_sources(pages: list[dict], terms: list[str]) -> dict:
    """Group byte-identical extracts. Compare only representatives, in citation order."""
    by_hash = {}
    for index, page in enumerate(pages, 1):
        text = page["markdown"]
        key = hashlib.sha256(text.encode("utf8", "surrogatepass")).hexdigest()
        by_hash.setdefault(key, []).append(index)
    groups = [{"citations": ids, "sha256": key, "chars": len(pages[ids[0]-1]["markdown"])}
              for key, ids in by_hash.items()]
    pairs = []
    skipped = [g["citations"][0] for g in groups[_MAX_TEXTS:]]
    clipped = []
    samples = {}
    if len(groups) > 1:
        for g in groups[:_MAX_TEXTS]:
            i = g["citations"][0]
            samples[i], partial = _sample(pages[i-1]["markdown"])
            if partial:
                clipped.append(i)
    safe = {}
    for i, j in combinations(samples, 2):
        pair = _align(samples[i], samples[j], terms)
        if not pair:
            continue
        if "difference" in pair:
            excerpts = []
            for index, (start, end) in zip((i, j), pair["difference"], strict=True):
                text = pages[index-1]["markdown"]
                if index not in safe:
                    safe[index] = scrub_credentials(text) == text
                lo, hi = max(0, start-32), min(len(text), end+32, start+96)
                excerpts.append({"start": lo, "end": hi, "excerpt": text[lo:hi]} if safe[index] else None)
            pair["contexts"] = excerpts
        pairs.append({"citations": [i, j], **pair})
    return {"groups": groups, "overlaps": pairs, "partial": clipped, "not_aligned": skipped,
            "independence": "unverified"}
