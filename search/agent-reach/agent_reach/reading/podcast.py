# -*- coding: utf-8 -*-
"""Podcast feed normalization and shownotes extraction (stdlib-only).

Provides a pure standard library implementation for podcast feed parsing,
deduplication, update detection, and clear distinction between:
- rss_summary: brief description/summary from the RSS XML feed.
- shownotes: rich/full shownotes from <content:encoded> or web SSR pages.
- transcript: official episode transcript references (e.g. <podcast:transcript>).

Rules & Boundaries:
1. URL sources require a caller-provided read_callback; default urlopen network
   paths are disallowed to enforce unified network, DNS, and deadline safety.
2. Feed XML is strictly bounded to <= 2 MiB; entries bounded to at most 32.
3. HTML shownotes NEVER masquerade as transcripts (HTML shownotes 不充当逐字稿).
4. Audio enclosures and transcripts are marked as unverified_reference (no auto download).
5. Supports both parsed XML dicts and feedparser.FeedParserDict objects.
6. Content update detection via content_hash (not just is_new).
"""

import contextlib
import datetime as dt
import email.utils
import hashlib
import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Set, Union

MAX_FEED_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ENTRIES = 32
MAX_PREVIOUS_IDS = 5000
MAX_EPISODES_LIMIT = 100
MAX_EXCERPT_CHARS = 24000

_XML_NAMESPACES = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "podcast": "https://podcastindex.org/namespace/1.0",
    "podcast_alt": "https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/1.0.md",
    "atom": "http://www.w3.org/2005/Atom",
}


def _strip_html(text: Optional[str]) -> str:
    """Strip HTML markup and unescape common HTML entities."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = re.sub(r"<[^>\n]+>", " ", text)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _stable_id(guid: Optional[str], audio_url: Optional[str], link: Optional[str], title: Optional[str]) -> str:
    """Generate a stable 16-character hexadecimal ID for an episode."""
    if guid and str(guid).strip():
        key = f"guid:{str(guid).strip()}"
    elif audio_url and str(audio_url).strip():
        clean_audio = str(audio_url).split("?")[0].strip()
        key = f"audio:{clean_audio}"
    elif link and str(link).strip():
        key = f"link:{str(link).strip()}"
    elif title and str(title).strip():
        key = f"title:{str(title).strip()}"
    else:
        key = "unknown_episode"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _compute_content_hash(title: str, summary: str, audio_url: Optional[str], shownotes=None, transcript=None) -> str:
    """Generate a 16-character hexadecimal hash of the episode content to detect updates."""
    raw = json.dumps([title.strip(), summary.strip(), (audio_url or '').split('?')[0].strip(),
                      shownotes, transcript], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _parse_duration(duration_str: Any) -> Optional[int]:
    """Parse duration into integer seconds from seconds or HH:MM:SS / MM:SS strings."""
    if duration_str is None:
        return None
    if isinstance(duration_str, (int, float)):
        return int(duration_str) if duration_str >= 0 else None
    val = str(duration_str).strip()
    if not val:
        return None
    if val.isdigit():
        return int(val)
    parts = val.split(":")
    with contextlib.suppress(ValueError, TypeError):
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(float(parts[2]))
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(float(parts[1]))
    return None


def _parse_date(date_str: Optional[str]) -> Optional[str]:
    """Parse RFC 2822 or ISO pubDate string into ISO 8601 UTC timestamp."""
    if not date_str or not isinstance(date_str, str):
        return None
    with contextlib.suppress(Exception):
        parsed_dt = email.utils.parsedate_to_datetime(date_str)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.timezone.utc)
        return parsed_dt.astimezone(dt.timezone.utc).isoformat()
    try:
        parsed_dt = dt.datetime.fromisoformat(date_str)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.timezone.utc)
        return parsed_dt.astimezone(dt.timezone.utc).isoformat()
    except Exception:
        return None


def _find_text(elem: ET.Element, tag_names: List[str]) -> Optional[str]:
    """Search for child text across standard and namespaced tag names."""
    for tag in tag_names:
        child = elem.find(tag, _XML_NAMESPACES)
        if child is not None and child.text:
            val = child.text.strip()
            if val:
                return val
    return None


def parse_podcast_feed(xml_content: str | bytes) -> Dict[str, Any]:
    """Parse RSS 2.0 XML feed into structured channel and raw item dicts.

    Strictly enforces MAX_FEED_BYTES <= 2 MiB and MAX_ENTRIES <= 32.
    """
    if isinstance(xml_content, str):
        xml_bytes = xml_content.encode("utf-8")
    elif isinstance(xml_content, (bytes, bytearray)):
        xml_bytes = bytes(xml_content)
    else:
        raise ValueError("Feed XML content must be str or bytes")

    if len(xml_bytes) > MAX_FEED_BYTES:
        raise ValueError(f"Feed XML exceeds maximum size limit of {MAX_FEED_BYTES} bytes (2 MiB)")

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as err:
        raise ValueError(f"Malformed XML podcast feed: {err}") from None

    channel = root.find("channel")
    if channel is None:
        if root.tag.endswith("feed"):  # Atom feed
            channel = root
        else:
            raise ValueError("Invalid podcast XML: missing <channel> element")

    feed_meta = {
        "title": _find_text(channel, ["title", "itunes:title"]) or "",
        "link": _find_text(channel, ["link"]) or "",
        "description": _strip_html(_find_text(channel, ["description", "itunes:summary"]) or "")[:MAX_EXCERPT_CHARS],
        "author": _find_text(channel, ["itunes:author", "managingEditor"]) or "",
    }

    image_elem = channel.find("itunes:image", _XML_NAMESPACES)
    if image_elem is not None and image_elem.get("href"):
        feed_meta["image"] = image_elem.get("href")
    else:
        img = channel.find("image/url")
        feed_meta["image"] = img.text.strip() if img is not None and img.text else None

    items = channel.findall("item")
    if not items and root.tag.endswith("feed"):
        items = channel.findall("{http://www.w3.org/2005/Atom}entry")

    raw_entries = []
    for item in items[:MAX_ENTRIES]:
        title = _find_text(item, ["title", "itunes:title"]) or ""
        link = _find_text(item, ["link"])
        if not link:
            link_elem = item.find("link")
            if link_elem is not None and link_elem.get("href"):
                link = link_elem.get("href")

        guid_elem = item.find("guid")
        guid = guid_elem.text.strip() if guid_elem is not None and guid_elem.text else None
        pub_date = _parse_date(_find_text(item, ["pubDate", "published", "updated"]))

        description = _find_text(item, ["description"]) or ""
        itunes_summary = _find_text(item, ["itunes:summary"]) or ""
        content_encoded = _find_text(item, ["content:encoded", "content"])
        duration_raw = _find_text(item, ["itunes:duration"])
        duration_seconds = _parse_duration(duration_raw)

        enclosure = item.find("enclosure")
        audio_info = None
        if enclosure is not None and enclosure.get("url"):
            audio_info = {
                "url": enclosure.get("url", ""),
                "type": enclosure.get("type", "audio/mpeg"),
                "length_bytes": int(enclosure.get("length", 0)) if (enclosure.get("length") or "").isdigit() else None,
                "unverified_reference": True,
            }

        transcript_info = None
        transcript_elem = item.find("podcast:transcript", _XML_NAMESPACES)
        if transcript_elem is None:
            transcript_elem = item.find("podcast_alt:transcript", _XML_NAMESPACES)
        if transcript_elem is not None and transcript_elem.get("url"):
            transcript_info = {
                "url": transcript_elem.get("url"),
                "type": transcript_elem.get("type", "text/vtt"),
                "unverified_reference": True,
            }

        raw_entries.append({
            "guid": guid,
            "title": title,
            "link": link or "",
            "published": pub_date,
            "duration_seconds": duration_seconds,
            "audio": audio_info,
            "description": description[:MAX_EXCERPT_CHARS],
            "itunes_summary": itunes_summary[:MAX_EXCERPT_CHARS],
            "content_encoded": content_encoded[:MAX_EXCERPT_CHARS] if content_encoded else None,
            "transcript": transcript_info,
        })

    return {
        "feed": feed_meta,
        "entries": raw_entries,
    }


def normalize_feed_entries(
    entries: List[Any],
    *,
    previous_ids: Optional[Union[Dict[str, str], Set[str], List[str]]] = None,
) -> List[Dict[str, Any]]:
    """Normalize raw feed entries into canonical episode schemas with deduplication.

    Accepts:
    - Raw dicts from parse_podcast_feed
    - Real feedparser.FeedParserDict objects (id/summary/content/enclosures)

    Distinguishes:
    - rss_summary: summary/description from RSS feed text
    - shownotes: rich/full text from content:encoded or SSR pages (if provided)
    - transcript: official transcript reference dict (HTML shownotes NEVER count as transcript)
    - content_hash: detects content changes for existing episodes
    """
    if not isinstance(entries, (list, tuple)):
        return []

    prev_map: Optional[Dict[str, Optional[str]]] = None
    if previous_ids is not None:
        if isinstance(previous_ids, dict):
            prev_map = {str(k): (str(v) if v is not None else None) for k, v in list(previous_ids.items())[:MAX_PREVIOUS_IDS]}
        elif isinstance(previous_ids, (set, list, tuple)):
            prev_map = {str(k): None for k in list(previous_ids)[:MAX_PREVIOUS_IDS]}

    seen_ids: Set[str] = set()
    normalized: List[Dict[str, Any]] = []

    for entry in list(entries)[:MAX_ENTRIES]:
        # Handle feedparser.FeedParserDict or standard dict
        guid = entry.get("id") or entry.get("guid")
        link = entry.get("link") or ""
        title = entry.get("title") or ""

        # Extract audio enclosure
        audio_info = None
        enclosures = entry.get("enclosures")
        if isinstance(enclosures, list) and enclosures:
            enc = enclosures[0]
            if isinstance(enc, dict) and enc.get("href"):
                audio_info = {
                    "url": enc.get("href", ""),
                    "type": enc.get("type", "audio/mpeg"),
                    "length_bytes": int(enc["length"]) if str(enc.get("length", "")).isdigit() else None,
                    "unverified_reference": True,
                }
        elif isinstance(entry.get("audio"), dict) and entry["audio"].get("url"):
            audio_info = dict(entry["audio"])
            audio_info["unverified_reference"] = True

        audio_url = audio_info.get("url") if audio_info else None
        ep_id = _stable_id(guid, audio_url, link, title)
        if ep_id in seen_ids:
            continue
        seen_ids.add(ep_id)

        # Summary / Description
        desc = entry.get("summary") or entry.get("description") or ""
        itunes_sum = entry.get("itunes_summary") or ""
        rss_summary = _strip_html(itunes_sum) or _strip_html(desc)
        rss_summary = rss_summary[:MAX_EXCERPT_CHARS]

        # Rich shownotes (content:encoded or content array)
        content_enc = None
        content_val = entry.get("content")
        if isinstance(content_val, list) and content_val:
            for item in content_val:
                if isinstance(item, dict) and item.get("value"):
                    content_enc = item["value"]
                    break
        if not content_enc:
            content_enc = entry.get("content_encoded")
        shownotes = _strip_html(content_enc)[:MAX_EXCERPT_CHARS] if content_enc else None

        # Official Transcript reference
        transcript_info = None
        raw_tr = entry.get("podcast_transcript") or entry.get("transcript") or entry.get("transcript_url")
        if isinstance(raw_tr, dict) and raw_tr.get("url"):
            transcript_info = {
                "url": raw_tr.get("url"),
                "type": raw_tr.get("type", "text/vtt"),
                "unverified_reference": True,
            }
        elif isinstance(raw_tr, str) and raw_tr.strip().startswith("http"):
            transcript_info = {
                "url": raw_tr.strip(),
                "unverified_reference": True,
            }

        # Content Hash calculation
        content_hash = _compute_content_hash(title, rss_summary, audio_url, shownotes, transcript_info)

        # Update and novelty detection
        is_new = None
        is_updated = None
        if prev_map is not None:
            if ep_id not in prev_map:
                is_new = True
                is_updated = False
            else:
                is_new = False
                prev_hash = prev_map.get(ep_id)
                is_updated = bool(prev_hash and prev_hash != content_hash)

        # Publication date & duration
        pub_date = _parse_date(entry.get("published") or entry.get("updated") or entry.get("pubDate"))
        duration = _parse_duration(entry.get("itunes_duration") or entry.get("duration") or entry.get("duration_seconds"))

        item = {
            "id": ep_id,
            "guid": guid,
            "title": title,
            "link": link,
            "published": pub_date,
            "duration_seconds": duration,
            "audio": audio_info,
            "rss_summary": rss_summary,
            "shownotes": shownotes,
            "transcript": transcript_info,
            "has_transcript": bool(transcript_info),
            "content_hash": content_hash,
        }
        if is_new is not None:
            item["is_new"] = is_new
            item["is_updated"] = is_updated

        normalized.append(item)

    return normalized


def extract_shownotes_from_html(html_text: str) -> str:
    """Extract clean Shownotes text from an episode web page (e.g. Xiaoyuzhou SSR).

    Returns the extracted text if a dedicated shownotes/episode content container
    is identified; does NOT return entire page navigation or header/footer boilerplate.
    """
    if not html_text or not isinstance(html_text, str):
        return ""
    # Strip script, style, nav, header, footer, aside tags first to prevent navigation pollution
    cleaned = re.sub(
        r"<(script|style|nav|header|footer|aside)[^>]*>.*?</\1>",
        " ",
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Search for specific shownotes / episode description container
    match = re.search(
        r'<(?:div|article|section)[^>]*class=["\'][^"\']*(?:shownotes|episode-description|ep-content|episode-content|podcast-description|rich-text)[^"\']*["\'][^>]*>(.*?)</(?:div|article|section)>',
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    if match:
        extracted = _strip_html(match.group(1))
        if len(extracted) >= 15:
            return extracted[:MAX_EXCERPT_CHARS]

    # Search for an <article> or <main> container with substantial text
    match_article = re.search(
        r'<(?:article|main)[^>]*>(.*?)</(?:article|main)>',
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    if match_article:
        extracted = _strip_html(match_article.group(1))
        if len(extracted) >= 30:
            return extracted[:MAX_EXCERPT_CHARS]

    # If no specific content container is matched, do NOT treat whole-page navigation as shownotes
    return ""


def podcast(
    source: str,
    *,
    read_callback: Optional[Callable[[str], Any]] = None,
    previous_ids: Optional[Union[Dict[str, str], Set[str], List[str]]] = None,
    fetch_shownotes: bool = False,
    max_episodes: int = 20,
) -> Dict[str, Any]:
    """High-level pure stdlib podcast reading and normalization API.

    Args:
        source: XML feed string or HTTP(S) URL. (URLs MUST provide read_callback).
        read_callback: Function (url: str) -> str|dict to fetch feeds or episode HTML.
        previous_ids: Optional set/dict of previously seen episode IDs for update detection.
        fetch_shownotes: Whether to fetch episode HTML shownotes for missing descriptions.
        max_episodes: Maximum episodes to return (bounded 1..100).

    Returns:
        Structured envelope with feed metadata and normalized episodes.
    """
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Podcast source must be a non-empty string or URL")

    if type(max_episodes) is not int or max_episodes < 1 or max_episodes > MAX_EPISODES_LIMIT:
        raise ValueError(f"max_episodes must be an integer between 1 and {MAX_EPISODES_LIMIT}")

    parsed_url = urllib.parse.urlsplit(source)
    if parsed_url.scheme in {"http", "https"}:
        if read_callback is None:
            raise ValueError(
                "read_callback is required for URL sources to enforce unified network and safety controls"
            )
        raw_res = read_callback(source)
        if isinstance(raw_res, dict):
            st = raw_res.get("state", "ok")
            if st not in {"read_ok", "ok", "fetched_unverified"}:
                raise ValueError(f"Failed to fetch podcast feed: state={st}")
            xml_text = raw_res.get("text") or raw_res.get("raw") or ""
        else:
            xml_text = str(raw_res)
    else:
        xml_text = source

    parsed_feed = parse_podcast_feed(xml_text)
    episodes = normalize_feed_entries(parsed_feed["entries"], previous_ids=previous_ids)
    episodes = episodes[:max_episodes]

    # Optional shownotes enhancement with typed status reporting
    if fetch_shownotes and read_callback is not None:
        for ep in episodes:
            if not ep.get("shownotes") and ep.get("link"):
                try:
                    res = read_callback(ep["link"])
                    if isinstance(res, dict):
                        st = res.get("state", "ok")
                        if st in {"read_ok", "ok", "fetched_unverified"}:
                            raw_text = res.get("text") or res.get("content") or ""
                            if "<" in raw_text and ">" in raw_text:
                                extracted = extract_shownotes_from_html(raw_text)
                                if extracted:
                                    ep["shownotes"] = extracted
                                    ep["shownotes_status"] = "ok"
                                else:
                                    ep["shownotes_status"] = "unknown"
                            elif raw_text.strip():
                                ep["shownotes"] = raw_text.strip()[:MAX_EXCERPT_CHARS]
                                ep["shownotes_status"] = "ok" if st in {"read_ok", "ok"} else "partial"
                            else:
                                ep["shownotes_status"] = "unknown"

                            if "content_hash" in res:
                                ep["shownotes_hash"] = res["content_hash"]
                        else:
                            ep["shownotes_status"] = st
                    elif isinstance(res, str) and res.strip():
                        extracted = extract_shownotes_from_html(res)
                        if extracted:
                            ep["shownotes"] = extracted
                            ep["shownotes_status"] = "ok"
                        else:
                            ep["shownotes_status"] = "unknown"
                    else:
                        ep["shownotes_status"] = "unknown"
                except Exception as exc:
                    ep["shownotes_status"] = "fetch_failed"
                    ep["shownotes_error"] = str(exc)

    new_count = sum(1 for ep in episodes if ep.get("is_new") is True) if previous_ids is not None else 0
    updated_count = sum(1 for ep in episodes if ep.get("is_updated") is True) if previous_ids is not None else 0

    return {
        "state": "read_ok",
        "feed": parsed_feed["feed"],
        "episodes": episodes,
        "total_episodes": len(episodes),
        "new_count": new_count,
        "updated_count": updated_count,
        "has_transcripts": any(ep.get("has_transcript") for ep in episodes),
    }
