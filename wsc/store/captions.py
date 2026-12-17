"""Find caption witnesses. Never download media or infer speech from a subtitle."""
from __future__ import annotations

import html
import re
from bisect import bisect_right
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from wsc.kernel.net_guard import NetGuardError, validate_public_url

_LIMIT = 2 * 1024 * 1024
_SRT = re.compile(r"(?m)^(\d{2,}:[0-5]\d:[0-5]\d),(\d{3}) --> (\d{2,}:[0-5]\d:[0-5]\d),(\d{3})[ \t]*$")
_CJK = re.compile(r"(?<=[一-鿿ぁ-ヿ]) (?=[一-鿿ぁ-ヿ])")
_STAMP = r"(?:[0-9]{1,6}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}"
_TIMING = re.compile(rf"{_STAMP}[ \t]+-->[ \t]+{_STAMP}(?:[ \t].*)?")


def _clean(s):
    return _CJK.sub("", " ".join(s.split()))


def _public(url, base=None):
    try:
        if not url or any(c in url for c in "?#\\\r\n\t"):
            return None
        value = validate_public_url(urljoin(base or "", url), resolve_dns=False)[0]
        if base and urlsplit(value)[:2] != urlsplit(base)[:2]:
            return None
        return value
    except (ValueError, NetGuardError):
        return None


def _get(url):
    from wsc.fetch.router import fetch

    page = fetch(url, engine="http", respect_robots=True, exact_url=True, prefer_html=True, timeout=15)
    if page.error or page.status != 200 or page.url != url:
        raise ValueError("robots_denied" if page.status == 451 else f"caption_fetch_failed_{page.status}")
    return page


def _tracks(page):
    from selectolax.lexbor import LexborHTMLParser

    dom = LexborHTMLParser(page.html)
    if dom.css_first("base[href]"):
        raise ValueError("unsupported_caption_base")
    tracks = []
    for i, node in enumerate(dom.css("video, audio"), 1):
        media = node.attributes.get("src")
        if not media and (src := node.css_first("source[src]")):
            media = src.attributes["src"]
        video = node.attributes.get("data-youtube-id") or ""
        for track in node.css("track[src]"):
            a = track.attributes
            if (a.get("kind") or "subtitles").lower() not in {"captions", "subtitles"}:
                continue
            if len(tracks) >= 100:
                raise ValueError("too_many_caption_tracks")
            tracks.append(dict(track=len(tracks)+1, media=i, language=(a.get("srclang") or "")[:32],
                               source=_public(a["src"], page.url), playback=_public(media, page.url),
                               youtube=video if re.fullmatch(r"[\w-]{11}", video, re.ASCII) else None))
    return tracks


def _load(target, track, info):
    if not target.startswith(("https://", "http://")):
        path = Path(target).expanduser()
        if track or path.suffix.lower() not in {".vtt", ".srt"} or not path.is_file():
            raise ValueError("expected_local_vtt_or_srt")
        with path.open("rb") as f:
            data = f.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise ValueError("caption_too_large")
        return data.decode("utf-8-sig")
    url = _public(target)
    if not url:
        raise ValueError("invalid_caption_url")
    info["url"] = url
    page = _get(url)
    if page.html:
        options = _tracks(page)
        if not options:
            raise ValueError("no_html_caption_tracks")
        if (track is None and len(options) != 1) or (track and track > len(options)):
            info["tracks"] = options
            raise ValueError("select_track")
        chosen = options[(track or 1)-1]
        info.update(chosen)
        if not chosen["source"]:
            raise ValueError("unsupported_caption_origin_or_url")
        page = _get(chosen["source"])
    elif track:
        raise ValueError("track_requires_html")
    kind = page.meta.get("content_type", "").split(";")[0].strip()
    if kind not in {"text/vtt", "application/x-subrip", "text/plain"}:
        raise ValueError("unsupported_caption_type")
    info["source"] = page.url
    return page.markdown.lstrip("\ufeff")


def _groups(text):
    from yt_dlp.webvtt import CueBlock, ParseError, parse_fragment

    if len(text.encode()) > _LIMIT:
        raise ValueError("caption_too_large")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\ufffd" in text or "\x00" in text or "X-TIMESTAMP-MAP" in text:
        raise ValueError("invalid_or_segmented_caption")
    if not text.startswith("WEBVTT"):
        text, count = _SRT.subn(r"\1.\2 --> \3.\4", text)
        if not count:
            raise ValueError("invalid_caption")
        text = "WEBVTT\n\n" + text
    for line in text.splitlines():
        if "-->" in line and not _TIMING.fullmatch(line):
            raise ValueError("invalid_caption")
    group = []
    number = 0
    previous = -1
    last_voice = None
    try:
        for b in parse_fragment((text + "\n\n").encode()):
            if not isinstance(b, CueBlock):
                continue
            number += 1
            start, end = b.start // 90, b.end // 90  # yt-dlp uses 90 kHz MPEG ticks
            if number > 20000 or start < previous or end <= start or "-->" in b.text or len(b.text) > 8192:
                raise ValueError("invalid_caption")
            previous = start
            voice = re.findall(r"<v(?:\.[^ >]+)*\s+([^>]*)>", b.text)
            if len(voice) > 1:
                raise ValueError("multiple_speakers_in_cue")
            line = _clean(html.unescape(re.sub(r"<[^<>]*>", "", b.text)))
            if group and (not 0 <= start-group[-1][2] <= 500 or voice != last_voice or not line):
                yield group
                group = []
            last_voice = voice
            if line:
                group.append((number, start, end, line))
        if group:
            yield group
        if not number:
            raise ValueError("empty_captions")
    except (ParseError, OverflowError) as exc:
        raise ValueError("invalid_caption") from exc


def _hits(group, phrase):
    offsets, parts, size = [], [], 0
    for _, _, _, line in group:
        if parts and not _CJK.search(parts[-1][-1] + " " + line[0]):
            parts.append(" ")
            size += 1
        offsets.append(size)
        parts.append(line)
        size += len(line)
    body = "".join(parts)
    pos = body.find(phrase)
    while pos >= 0:
        last = pos + len(phrase)
        i, j = bisect_right(offsets, pos)-1, bisect_right(offsets, last-1)-1
        left, right = group[i], group[j]
        a, z = offsets[i], offsets[j] + len(right[3])
        excerpt = ("…" if pos-a > 48 else "") + body[max(a, pos-48):min(z, last+48)]
        if z-last > 48:
            excerpt += "…"
        yield dict(first_cue=left[0], last_cue=right[0], start_ms=left[1], end_ms=right[2],
                   excerpt=excerpt)
        pos = body.find(phrase, last)


def _stamp(ms):
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02}.{ms%1000:03}"


def find_caption(target, phrase, track=None):
    info = dict(ok=False, engine="yt_dlp.webvtt", basis="captions", audio_verified=False)
    phrase = _clean(phrase or "")
    if not 1 <= len(phrase) <= 300 or (track is not None and (type(track) is not int or track < 1)):
        return dict(info, error="invalid_caption_query")
    matches = []
    total = 0
    try:
        for group in _groups(_load(target, track, info)):
            for hit in _hits(group, phrase):
                total += 1
                if len(matches) < 8:
                    matches.append(hit)
    except ImportError as exc:
        return dict(info, error="install_captions_extra" if (exc.name or "").startswith("yt_dlp")
                    else "caption_parser_unavailable")
    except (OSError, UnicodeError):
        return dict(info, error="unreadable_utf8_captions")
    except ValueError as exc:
        code = str(exc)
        return dict(info, error=code if re.fullmatch("[a-z0-9_]{1,60}", code) else "invalid_caption")
    if not matches:
        return dict(info, error="caption_not_found", matches=[])
    lines = [f"字幕命中 {total} 处，展示 {len(matches)} 处。时间为整条字幕范围，未核听音轨。"]
    for m in matches:
        start, end = m["start_ms"], m["end_ms"]
        if info.get("playback"):
            m["playback_url"] = f"{info['playback']}#t={start/1000:.3f},{end/1000:.3f}"
        elif info.get("youtube"):
            m["playback_url"] = f"https://www.youtube.com/watch?v={info['youtube']}&t={start//1000}s"
        lines.append(f"{_stamp(start)}–{_stamp(end)}　{m['excerpt']}")
        if m.get("playback_url"):
            lines.append(m["playback_url"])
    return dict(info, ok=True, matches=matches, total=total, truncated=total > len(matches),
                markdown="\n\n".join(lines))
