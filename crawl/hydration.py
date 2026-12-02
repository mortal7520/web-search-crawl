"""Pure-Python hydration payload extractor: JSON-LD, Next.js __NEXT_DATA__, React 19 RSC Flight, & XHR JSON."""

from __future__ import annotations

import json
import re
from typing import Any

_NEXT_DATA_RE = re.compile(
    r"""<script\b[^>]*\bid=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""",
    re.S | re.I,
)
_JSONLD_RE = re.compile(
    r"""<script\b[^>]*\btype=["']application/ld\+json["'][^>]*>(.*?)</script>""",
    re.S | re.I,
)
_RSC_PUSH_RE = re.compile(
    r"""self\.__next_f\.push\(\s*\[\s*\d+\s*,\s*("(?:[^"\\]|\\.)*")\s*\]\s*\)""",
    re.S,
)
_JS_NOISE_RE = re.compile(
    r"(?:^\$L?[0-9a-zA-Z_]+$|^https?://\S+$|^/[a-zA-Z0-9._/-]+$|^(?:static|chunks|webpack|_next)/|"
    r"\bfunction\s*\(|\bwindow\.__|\bdocument\.createElement\b|@media\s*\(|^\{\s*\"@context\"|font-family\s*:)",
    re.I,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PROSE_PRIORITY_KEYS = frozenset({
    "articlebody", "body", "content", "markdown", "md", "text", "summary",
    "abstract", "description", "headline", "title", "subtitle", "excerpt",
    "lead", "paragraph", "paragraphs", "sections", "answer", "question",
})
_SKIP_KEYS = frozenset({
    "classname", "class", "style", "href", "src", "icon", "svg", "path",
    "id", "key", "nonce", "checksum", "hash", "token", "csrf", "cookie",
    "cookies", "auth", "authorization", "buildid", "assetprefix", "gssp",
    "scriptloader", "webpack", "__typename",
})


def _clean_text(s: str) -> str:
    s = _HTML_TAG_RE.sub(" ", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _looks_like_prose(text: str) -> bool:
    s = text.strip()
    if len(s) < 28:
        return False
    if _JS_NOISE_RE.search(s):
        return False
    code_punct = sum(s.count(ch) for ch in "{};<>=")
    if len(s) > 0 and (code_punct / len(s)) > 0.14:
        return False
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    words = len(re.findall(r"[A-Za-z0-9]{2,}", s))
    return cjk >= 10 or words >= 5


def _harvest_strings(
    obj: Any,
    out: list[tuple[int, str, str]],
    *,
    seen: set[str],
    depth: int = 0,
    parent_key: str = "",
) -> None:
    if depth > 14 or len(out) >= 120:
        return
    if isinstance(obj, str):
        s = _clean_text(obj)
        pk = parent_key.lower()
        min_len = 16 if pk in {"title", "headline", "subtitle"} else 28
        if len(s) >= min_len and (pk in {"title", "headline"} or _looks_like_prose(s)):
            norm = s.lower()[:180]
            if norm not in seen:
                seen.add(norm)
                prio = 2 if pk in _PROSE_PRIORITY_KEYS else 1
                out.append((prio, pk, s))
        return
    if isinstance(obj, list):
        for item in obj[:250]:
            _harvest_strings(item, out, seen=seen, depth=depth + 1, parent_key=parent_key)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _SKIP_KEYS:
                continue
            _harvest_strings(v, out, seen=seen, depth=depth + 1, parent_key=kl)


def _format_harvested(entries: list[tuple[int, str, str]], title_hint: str = "") -> tuple[str, str]:
    if not entries:
        return "", ""
    lines: list[str] = []
    plain_parts: list[str] = []
    title = title_hint.strip()
    if not title:
        for _, pk, txt in entries:
            if pk in {"title", "headline"} and 6 <= len(txt) <= 220:
                title = txt
                break
    if title:
        lines.append(f"# {title}")
        plain_parts.append(title)
    ordered = sorted(enumerate(entries), key=lambda pair: (-pair[1][0], pair[0]))
    emitted_title = title.lower()
    for _, (_, pk, txt) in ordered:
        if txt.lower() == emitted_title:
            continue
        if pk in {"subtitle", "heading"} and len(txt) <= 180:
            lines.append(f"## {txt}")
        else:
            lines.append(txt)
        plain_parts.append(txt)
    md = "\n\n".join(lines).strip()
    plain = "\n".join(plain_parts).strip()
    return md, plain


def extract_jsonld_article(html: str) -> tuple[str, str]:
    """Extract structured article/FAQ/TechArticle content from JSON-LD script tags."""
    if not html or "ld+json" not in html.lower():
        return "", ""
    blocks: list[dict[str, Any]] = []
    for m in _JSONLD_RE.finditer(html):
        raw = m.group(1).strip()
        if not raw or len(raw) > 1_000_000:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        stack = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, list):
                stack.extend(cur[:100])
            elif isinstance(cur, dict):
                if isinstance(cur.get("@graph"), list):
                    stack.extend(cur["@graph"][:100])
                blocks.append(cur)

    lines: list[str] = []
    plain: list[str] = []
    seen: set[str] = set()
    for b in blocks:
        body = b.get("articleBody") or b.get("text")
        if not isinstance(body, str) or len(body.strip()) < 100:
            continue
        headline = str(b.get("headline") or b.get("name") or "").strip()
        desc = str(b.get("description") or "").strip()
        clean_body = _clean_text(body)
        sig = clean_body[:160].lower()
        if sig in seen:
            continue
        seen.add(sig)
        if headline:
            lines.append(f"# {headline}")
            plain.append(headline)
        if desc and desc.lower() not in clean_body.lower():
            lines.append(f"> {desc}")
            plain.append(desc)
        lines.append(clean_body)
        plain.append(clean_body)
    return "\n\n".join(lines).strip(), "\n".join(plain).strip()


def extract_next_data(html: str) -> dict[str, Any] | None:
    """Parse Next.js Pages Router <script id='__NEXT_DATA__'> JSON payload."""
    if not html or "__NEXT_DATA__" not in html:
        return None
    m = _NEXT_DATA_RE.search(html)
    if not m:
        return None
    raw = m.group(1).strip()
    if not raw or len(raw) > 4_000_000:
        return None
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _parse_rsc_flight_stream(stream_text: str) -> list[Any]:
    """Parse Next.js App Router / React 19 flight frames (`id:json` or `id:Tlen,text`)."""
    parsed: list[Any] = []
    if not stream_text:
        return parsed
    pos = 0
    n = len(stream_text)
    while pos < n and len(parsed) < 200:
        nl = stream_text.find("\n", pos)
        line = stream_text[pos:] if nl == -1 else stream_text[pos:nl]
        next_pos = n if nl == -1 else nl + 1
        colon = line.find(":")
        if colon <= 0 or colon > 8:
            pos = next_pos
            continue
        rest = line[colon + 1 :]
        if not rest:
            pos = next_pos
            continue
        if rest.startswith("T"):
            comma = rest.find(",")
            if comma > 1:
                try:
                    tlen = int(rest[1:comma], 16)
                    start_off = pos + colon + 1 + comma + 1
                    chunk = stream_text[start_off : start_off + tlen]
                    if chunk:
                        parsed.append(chunk)
                    pos = max(next_pos, start_off + tlen)
                    continue
                except ValueError:
                    pass
        if rest[0] in "{[\"":
            try:
                parsed.append(json.loads(rest))
            except Exception:
                if len(rest) >= 40:
                    parsed.append(rest)
        pos = next_pos
    return parsed


def extract_rsc_flight(html_or_chunks: str | list[str]) -> tuple[str, str]:
    """Extract readable content from inline `self.__next_f.push` scripts or raw `text/x-component` frames."""
    streams: list[str] = []
    if isinstance(html_or_chunks, list):
        streams.extend(str(c) for c in html_or_chunks if c)
    elif isinstance(html_or_chunks, str) and html_or_chunks:
        if "__next_f.push" in html_or_chunks:
            buf: list[str] = []
            for m in _RSC_PUSH_RE.finditer(html_or_chunks):
                try:
                    decoded = json.loads(m.group(1))
                    if isinstance(decoded, str):
                        buf.append(decoded)
                except Exception:
                    continue
            if buf:
                streams.append("".join(buf))
        elif re.match(r"^[0-9a-fA-F]{1,6}:", html_or_chunks.lstrip()):
            streams.append(html_or_chunks)

    if not streams:
        return "", ""

    entries: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    for st in streams:
        frames = _parse_rsc_flight_stream(st)
        for frame in frames:
            _harvest_strings(frame, entries, seen=seen)
    return _format_harvested(entries)


def extract_xhr_json_markdown(payloads: list[dict[str, Any] | str]) -> tuple[str, str]:
    """Extract high-signal textual content from captured XHR/Fetch JSON or RSC payloads."""
    entries: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    rsc_chunks: list[str] = []
    for item in payloads:
        if isinstance(item, str):
            s = item.strip()
            if not s:
                continue
            if s[0] in "{[":
                try:
                    _harvest_strings(json.loads(s), entries, seen=seen)
                    continue
                except Exception:
                    pass
            rsc_chunks.append(s)
        elif isinstance(item, dict):
            _harvest_strings(item, entries, seen=seen)
    if rsc_chunks:
        rmd, rtxt = extract_rsc_flight(rsc_chunks)
        if len(rtxt) >= 120:
            return rmd, rtxt
    return _format_harvested(entries)


def extract_hydration_markdown(
    html: str,
    url: str = "",
    *,
    extra_chunks: list[dict[str, Any] | str] | None = None,
    min_chars: int = 120,
) -> tuple[str, str, str]:
    """Try JSON-LD -> __NEXT_DATA__ -> React 19 RSC Flight -> captured XHR payloads.

    Returns `(markdown, plain_text, source_kind)` where `source_kind` is empty if below `min_chars`.
    """
    _ = url
    md, txt = extract_jsonld_article(html)
    if len(txt) >= min_chars:
        return md, txt, "jsonld"

    ndata = extract_next_data(html)
    if ndata:
        props = ndata.get("props", ndata)
        entries: list[tuple[int, str, str]] = []
        _harvest_strings(props, entries, seen=set())
        md, txt = _format_harvested(entries)
        if len(txt) >= min_chars:
            return md, txt, "next_data"

    md, txt = extract_rsc_flight(html)
    if len(txt) >= min_chars:
        return md, txt, "rsc_flight"

    if extra_chunks:
        md, txt = extract_xhr_json_markdown(extra_chunks)
        if len(txt) >= min_chars:
            return md, txt, "xhr_json"

    return "", "", ""
