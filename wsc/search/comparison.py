"""Evidence about the retrieved text, never a vote count or a claim of authorship."""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from difflib import SequenceMatcher
from itertools import combinations, islice
from urllib.parse import urlsplit

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.fusion import candidate_key
from wsc.search.standards import Standard


_REFERENCE = re.compile(
    r"(?i)(?:\bRFC[ -]?([1-9][0-9]{0,4})\b[ ,]*(?:section\s+|§\s*)"
    r"|https://www\.rfc-editor\.org/rfc/rfc([1-9][0-9]{0,4})(?:\.html)?#section-)"
    r"([1-9][0-9]{0,4}(?:\.[0-9]{1,4}){0,7})(?!\w|\.\d)"
    r"|\b(?:doi:\s*|https://doi\.org/)(10\.[0-9]{4,9}/[-._;/a-z0-9]{1,128})(?=$|[\s\])>,])"
    r"|(?:\barxiv:\s*|https://arxiv\.org/abs/)([0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}"
    r"(?:v[1-9][0-9]{0,4})?)(?=$|[\s\])>,*]|\.(?:\s|$))")


def _reference_matches(text):
    # Bibliographies often start after the article body. Keep absolute offsets
    # and include boundary context so cutting a window cannot invent a shorter ID.
    head = 96_000
    for match in islice(_REFERENCE.finditer(text, 0, head + 256), 96):
        if match.start() < head:
            yield match
    if len(text) > head:
        start = max(head, len(text) - 128_000)
        yield from islice(_REFERENCE.finditer(text, start), 96)


def _reference_key(match):
    if match[4]:
        return "doi", match[4].rstrip(".").lower()
    if match[5]:
        return "arXiv", match[5].lower()
    return "RFC", match[1] or match[2], match[3]


# Mintlify's index notice, measured on its own docs, Firecrawl and LangChain.
# SHA-256 of the entire LF-normalised block with the self-index URL replaced
# by <INDEX>. Even one extra word is substantive until proven otherwise.
_INDEX_NOTICE = "552e6a21068773cd932663b3277b644e9685154e88bd891419025bc9eedc9295"


def _index_end(page: dict) -> int:
    text = page["markdown"]
    boundary = re.search(r"\r?\n\r?\n", text[:512])
    if not boundary or not text.startswith("> "):
        return 0
    header = text[:boundary.start()].replace("\r\n", "\n")
    url = page.get("url", "")
    index = next((v for v in header.split() if v.startswith("https://")), "")
    if not index:
        return 0
    try:
        base = urlsplit(url)
    except ValueError:
        return 0
    if base.scheme != "https" or not base.hostname or base.hostname != base.netloc:
        return 0
    if index not in ("https://" + base.hostname + "/llms.txt", "https://" + base.hostname + "/docs/llms.txt"):
        return 0
    marker = header.replace(index, "<INDEX>").encode("utf-8", "surrogatepass")
    digest = hashlib.sha256(marker).hexdigest()
    return boundary.end() if digest == _INDEX_NOTICE else 0


def compare_full_pair(left: str, right: str, *, index_pages=()) -> str:
    """Screen a proposed pair for reused text and IDs, never certify independence."""
    if not left or not right or max(len(left), len(right)) > 96_000:
        return "not_compared"
    index_ends = ()
    if index_pages:
        # Derive offsets from actual materials. Never trust caller-supplied slices.
        if len(index_pages) != 2 or tuple(p["markdown"] for p in index_pages) != (left, right):
            return "not_compared"
        index_ends = tuple(_index_end(p) for p in index_pages)
        if not all(index_ends):
            return "not_compared"
        # Short links may fit under a single text window. Use existing extracted
        # destinations to catch a common source or one page citing the other.
        paths = []
        for page in index_pages:
            paths.append({candidate_key(page["url"])} | {
                candidate_key(href) for href in page.get("links") or () if isinstance(href, str) and href
            })
        if paths[0] & paths[1]:
            return "shared_reference"
    refs, texts = [], []
    for i, body in enumerate((left, right)):
        cited = list(islice(_REFERENCE.finditer(body), 97))
        if len(cited) > 96:
            return "reference_limit"
        refs.append({_reference_key(m) for m in cited})
        # Keep the original size and reference checks, even for a known notice.
        prose = body[index_ends[i]:] if index_ends else body
        texts.append("".join(c for c in prose.casefold() if c.isalnum()))
    if refs[0] & refs[1]:
        return "shared_reference"
    # Index every 16th 32-character window in one text, check every window
    # of the other. Any shared 48-character run contains an indexed window,
    # whatever the offsets. Exact string comparisons, no probabilistic hashes.
    a, b = sorted(texts, key=len)
    if index_ends and len(a) < 32:
        return "not_compared"
    # After excluding the exact header, check *every* window. Re-aligning
    # the old 16-character stride could otherwise lose a shorter match.
    stride = 1 if index_ends else 16
    samples = {a[i:i+32] for i in range(0, len(a)-31, stride)}
    if any(b[i:i+32] in samples for i in range(len(b)-31)):
        return "text_overlap"
    return "shared_index_only" if index_ends else "no_overlap_detected"


def _mentions(pages, groups):
    """Literal references in distinct extracts. Never infer copying or follow an address."""
    references = {}
    for group in groups:
        i = group["citations"][0]
        text = pages[i-1]["markdown"]
        for match in _reference_matches(text):
            key = _reference_key(match)
            references.setdefault(key, {}).setdefault(i, dict(citation=i, start=match.start(), end=match.end(),
                                                             excerpt=scrub_credentials(match[0])))
    return references


def cited_candidate(pages, candidates):
    """Choose only an existing result. A mention cannot authorize a new destination."""
    paths = {}
    for url in candidates:
        if url.startswith("https://arxiv.org/abs/"):
            paths[url] = ("arXiv", url.removeprefix("https://arxiv.org/abs/"))
        elif url.startswith("https://doi.org/"):
            paths[url] = ("doi", url.removeprefix("https://doi.org/").lower())
    if not paths or len(pages) < 2:
        return None
    references = _mentions(pages, _groups(pages))
    for url, key in paths.items():
        points = references.get(key, {})
        if len(points) >= 2:
            return url, " ".join(key), [pages[i-1]["url"] for i in points]


def shared_references(pages, groups):
    references = _mentions(pages, groups)
    by_url = {page.get("url"): i for i, page in enumerate(pages, 1)}
    rows = []
    for key, points in references.items():
        if len(points) < 2:
            continue
        row = dict(identifier=" ".join(key), mentions=list(points.values()))
        if key[0] == "RFC":
            standard = Standard(*key[1:])
            index = by_url.get(standard.url)
            if index and index not in points:
                page = pages[index-1]
                if (page.get("meta") or {}).get("final_url") == standard.url:
                    proof = standard.locate(page["markdown"])
                    if "error" not in proof:
                        row["source"] = dict(citation=index, **proof)
                        for paragraph in re.finditer(r"[^\n]+(?:\n[^\n]+)*", proof["excerpt"]):
                            if re.search(r"\b(?:SHOULD|MUST)\s+NOT\b", paragraph[0]):
                                start = proof["start"] + paragraph.start()
                                row["qualification"] = dict(start=start, end=start+len(paragraph[0]),
                                                            excerpt=paragraph[0])
                                break
        rows.append(row)
        if len(rows) == 12:
            break
    return rows

# Preserve case, punctuation, digits and negation. Align Han characters without
# a dictionary. Only whitespace BETWEEN tokens is ignored for local alignment.
_TOKEN = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+|\S")
_MAX_TEXTS = 8
_MAX_TOKENS = 1800


def _sample(text: str) -> tuple[list, bool]:
    matches = list(islice(_TOKEN.finditer(text), _MAX_TOKENS + 1))
    # Bound the number of equal-token index pairs without silently treating
    # frequent words as junk. Cauchy-Schwarz bounds each pair of samples.
    counts = Counter(m[0] for m in matches)
    if sum(n*n for n in counts.values()) > 100_000:
        return matches[:300], True
    return matches[:_MAX_TOKENS], len(matches) > _MAX_TOKENS


def _span(tokens: list, start: int, end: int) -> tuple[int, int]:
    pos = tokens[start].start() if start < len(tokens) else tokens[-1].end()
    return pos, tokens[end - 1].end() if end > start else pos


def _align(left: list, right: list, terms: list[str]) -> dict | None:
    """Point to one shared stretch and one nearby difference. Never merge by similarity."""
    if not left or not right:
        return None
    seq = SequenceMatcher(None, [m[0] for m in left], [m[0] for m in right], autojunk=False)
    block = max(seq.get_matching_blocks(), key=lambda b: b.size)
    a, b, n = block
    if n < 8:
        return None
    common = "".join(m[0] for m in left[a:a + n])
    if sum(c.isalnum() for c in common) < 48 or len(set(common)) < 12:
        return None
    item = {"shared": [_span(left, a, a+n), _span(right, b, b+n)]}
    # Prefer changes surrounded by common text. A new header/footer alone
    # does not establish a revision. Offsets refer to the unmodified extract.
    best = None
    ops = seq.get_opcodes()
    for ix, (tag, i, j, k, l) in enumerate(ops):
        if tag == "equal" or ix == 0 or ix == len(ops)-1 or max(j-i, l-k) > 20:
            continue
        # Ignore unrelated stretches between tiny, incidental word matches.
        flanks = i - ops[ix-1][1], ops[ix+1][2] - j
        if min(flanks) < 3 or max(flanks) < 8:
            continue
        spans = [_span(left, i, j), _span(right, k, l)]
        if any(end-start > 96 for start, end in spans):
            continue
        contexts = []
        for tokens, (start, end) in zip((left, right), spans, strict=True):
            text = tokens[0].string
            lo = max(text.rfind("\n", max(0, start-48), start)+1, start-48)
            contexts.append(text[lo:min(end+72, start+128)])
        if any("](" in c or "://" in c for c in contexts):
            continue
        local = " ".join(contexts).casefold()
        score = (sum(term in local for term in terms), tag == "replace", -(j-i+l-k))
        if best is None or score > best:
            best = score
            item["difference"] = spans
    return item


def _focus(text: str, terms: list[str]) -> dict:
    """Locate query-bearing sentences even after long, unrelated preliminaries."""
    lines = {}
    occurrences = Counter()
    if not terms:
        return lines
    for m in re.finditer(r"[^\n]+", text[:96000]):
        if not 48 <= len(m[0]) <= 720 or "](" in m[0] or "://" in m[0]:
            continue
        lower = m[0].casefold()
        score = sum(term in lower for term in terms)
        if not score:
            continue
        tokens = list(_TOKEN.finditer(text, m.start(), m.end()))
        if not 12 <= len(tokens) <= 300:
            continue
        key = tuple(t[0] for t in tokens[:3] + tokens[-3:])
        occurrences[m[0]] += 1
        lines.setdefault(key, {})[m[0], occurrences[m[0]]] = (score, tokens)
    return lines


def _focused_pair(left: dict, right: dict, terms: list[str]) -> dict | None:
    candidates = []
    for key, rows in left.items():
        if key not in right:
            continue
        # Repeated frames (e.g. changelogs) can contain unchanged statements.
        # Remove those before requiring an unambiguous one-to-one comparison.
        other = right[key]
        before, after = rows.keys() - other.keys(), other.keys() - rows.keys()
        if len(before) == len(after) == 1:
            sa, a = rows[before.pop()]
            sb, b = other[after.pop()]
            candidates.append((sa + sb, a, b))
    candidates.sort(key=lambda row: row[0], reverse=True)
    for _, a, b in candidates[:12]:
        found = _align(a, b, terms)
        if found and "difference" in found:
            return found
    return None


def _coverage(pages: list[dict], terms: list[str], groups: list[dict]) -> list[dict]:
    """Show which retrieved texts contain a query string, without interpreting absence."""
    matches = {term: [] for term in terms}
    for group in groups:
        ids = group["citations"]
        text = pages[ids[0]-1]["markdown"].casefold()
        for term in matches:
            if term in text:
                matches[term].extend(ids)
    coverage = {}
    for term, ids in matches.items():
        if ids and len(ids) < len(pages):
            coverage.setdefault(tuple(sorted(ids)), []).append(term)
    return [{"terms": words, "citations": list(ids)} for ids, words in coverage.items()]


def _groups(pages):
    by_hash = {}
    for index, page in enumerate(pages, 1):
        text = page["markdown"]
        key = hashlib.sha256(text.encode("utf8", "surrogatepass")).hexdigest()
        by_hash.setdefault(key, []).append(index)
    return [{"citations": ids, "sha256": key, "chars": len(pages[ids[0]-1]["markdown"])}
            for key, ids in by_hash.items()]


def compare_sources(pages: list[dict], terms: list[str]) -> dict:
    """Group byte-identical extracts. Compare only representatives, in citation order."""
    terms = list(dict.fromkeys(t.casefold() for t in terms[:32] if t))
    groups = _groups(pages)
    pairs = []
    skipped = [g["citations"][0] for g in groups[_MAX_TEXTS:]]
    clipped = []
    samples, focus = {}, {}
    if len(groups) > 1:
        for g in groups[:_MAX_TEXTS]:
            i = g["citations"][0]
            text = pages[i-1]["markdown"]
            samples[i], partial = _sample(text)
            focus[i] = _focus(text, terms)
            if partial:
                clipped.append(i)
    safe = {}
    for i, j in combinations(samples, 2):
        pair = _focused_pair(focus[i], focus[j], terms) or _align(samples[i], samples[j], terms)
        if not pair:
            continue
        # The raw alignment and all offsets stay in the original text.
        ends = [_index_end(pages[k-1]) for k in (i, j)]
        if all(stop and span[1] <= stop for span, stop in zip(pair["shared"], ends, strict=True)):
            pair["index_ends"] = ends
        if "difference" in pair:
            excerpts = []
            for index, (start, end) in zip((i, j), pair["difference"], strict=True):
                text = pages[index-1]["markdown"]
                if index not in safe:
                    safe[index] = scrub_credentials(text) == text
                lo, hi = max(0, start-32), min(len(text), end+72, start+128)
                excerpts.append({"start": lo, "end": hi, "excerpt": text[lo:hi],
                                 "value": text[start:end]} if safe[index] else None)
            pair["contexts"] = excerpts
        pairs.append({"citations": [i, j], **pair})
    return {"groups": groups, "overlaps": pairs, "partial": clipped, "not_aligned": skipped,
            "shared_references": shared_references(pages, groups),
            "independence": "unverified", "query_strings": _coverage(pages, terms, groups) if terms and len(groups) > 1 else []}


def source_relations(evidence, citations, bind):
    """Use the existing alignment, never interpret text groups as independent witnesses."""
    comparison = evidence.get("source_comparison", {})
    for group in comparison.get("groups", ()):
        if len(group["citations"]) > 1:
            yield dict(kind="same_text", citations=group["citations"])
    for link in evidence.get("discoveries", ()):
        i, j = citations.get(link["from"]), citations.get(link["to"])
        if i and j and i != j and (key := bind(i, "link_context", link)):
            yield dict(kind="links_to", citations=[i, j], anchor=key)
    for ref in comparison.get("shared_references", ()):
        anchors = {m["citation"]: key for m in ref["mentions"]
                   if (key := bind(m["citation"], "reference", m))}
        if len(anchors) < 2:
            continue
        row = dict(kind="shared_reference", identifier=ref["identifier"],
                   citations=list(anchors), anchors=list(anchors.values()))
        if source := ref.get("source"):
            i = source["citation"]
            if key := bind(i, "referenced_section", source):
                row["source"] = key
                if ref.get("qualification") and (key := bind(i, "qualification", ref["qualification"])):
                    row["qualification"] = key
        yield row
    for pair in comparison.get("overlaps", ()):
        row = dict(kind="text_overlap", citations=pair["citations"], shared=pair["shared"])
        if "index_ends" in pair:
            row["index_ends"] = pair["index_ends"]
        if pair.get("contexts") and all(pair["contexts"]):
            keys = [bind(i, "text_difference", ctx)
                    for i, ctx in zip(pair["citations"], pair["contexts"], strict=True)]
            if all(keys):
                row["difference"] = keys
        yield row
