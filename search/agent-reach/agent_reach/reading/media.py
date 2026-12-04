"""Anonymous, bounded yt-dlp metadata and actual timestamped caption retrieval.

The callback validates the input URL. yt-dlp owns subsequent extractor/CDN
requests; these are not pinned by the public HTML reader's DNS controls.
"""

import contextlib
import datetime as dt
import html
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from . import _subproc
from .content import decode_text


MAX_STDOUT = 4 * 1024 * 1024
MAX_STDERR = 128 * 1024
MAX_CAPTION_BYTES = 2 * 1024 * 1024
MAX_TEMP_BYTES = 8 * 1024 * 1024
METADATA_SECONDS = 55
CAPTION_SECONDS = 75
_LANGUAGE = re.compile(r"[a-zA-Z]{2,3}(?:[-_][a-zA-Z0-9]{1,8})*\Z")
_TIMING = re.compile(r"^\s*(\d{1,3}:\d{2}(?::\d{2})?[.,]\d{1,3})\s+-->\s+(\d{1,3}:\d{2}(?::\d{2})?[.,]\d{1,3})(?:\s+.*)?$")
_NOTE = "Anonymous yt-dlp delegation; extractor/CDN requests are not DNS-pinned by the public reader."


class MediaError(Exception):
    def __init__(self, state, reason):
        self.state, self.reason = state, reason
        super().__init__(reason)


def _video_target(url):
    parsed = urlsplit(url)
    host, query = (parsed.hostname or "").lower(), parse_qs(parsed.query)
    youtube = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be", "www.youtube-nocookie.com", "youtube-nocookie.com"}
    if host in youtube:
        if host in {"youtu.be", "www.youtu.be"}:
            video_id = parsed.path.strip("/")
        elif parsed.path.rstrip("/") == "/watch":
            video_id = query.get("v", [""])[0]
        else:
            match = re.fullmatch(r"/(?:shorts|live|embed)/([a-zA-Z0-9_-]{11})/?", parsed.path)
            video_id = match[1] if match else ""
        if re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
            return "youtube", "https://www.youtube.com/watch?" + urlencode({"v": video_id})
    elif host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
        match = re.fullmatch(r"/video/(BV[a-zA-Z0-9]{10}|[aA][vV]\d+)/?", parsed.path)
        if match:
            target = "https://www.bilibili.com/video/" + match[1]
            part = query.get("p", [None])[0]
            if part is not None:
                if len(part) > 5 or not part.isdecimal() or not 1 <= int(part) <= 10000:
                    raise MediaError("rejected", "Bilibili part number must be between 1 and 10000")
                target += "?" + urlencode({"p": int(part)})
            return "bilibili", target
    raise MediaError("rejected", "Use a single public YouTube video or Bilibili /video/BV… or /video/av… URL")


def _environment():
    # No inherited proxy, Python-path, plugin, or credential-bearing variables.
    if os.name == "nt":
        path_parts = [str(Path(sys.executable).resolve().parent)]
        node_dir = r"C:\Program Files\nodejs"
        if Path(node_dir).is_dir():
            path_parts.append(node_dir)
        sys32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        path_parts.append(sys32)
        env = {
            "PATH": os.pathsep.join(path_parts),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
        }
        for key in ("SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "LOCALAPPDATA", "USERPROFILE", "HOME"):
            val = os.environ.get(key)
            if val:
                env[key] = val
        return env
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONNOUSERSITE": "1"}
    if os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]
    return env


def _command(center):
    cands = [
        Path(center) / "venv/Scripts/yt-dlp.exe",
        Path(center) / "web-tools/python/bin/yt-dlp",
        Path(sys.executable).resolve().parent / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp"),
    ]
    executable = next((p for p in cands if p.is_file() and (os.name == "nt" or os.access(p, os.X_OK))), None)
    if executable is None:
        which_yt = shutil.which("yt-dlp")
        if which_yt and Path(which_yt).is_file():
            executable = Path(which_yt)
    if executable is None:
        raise MediaError("dependency_missing", "Pinned capability-center yt-dlp executable is unavailable")
    cmd = [str(executable), "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
           "--no-cookies", "--no-cookies-from-browser", "--no-update", "--no-playlist",
           "--skip-download", "--no-progress", "--color", "never", "--proxy", "",
           "--socket-timeout", "8", "--retries", "0", "--extractor-retries", "0",
           "--fragment-retries", "0", "--ignore-no-formats-error", "--no-check-formats",
           "--no-remote-components", "--no-js-runtimes", "--use-extractors", "Youtube,BiliBili,BiliBiliBangumi"]
    node_cands = [
        Path.home() / ".local/bin/node",
        Path(shutil.which("node") or "") if shutil.which("node") else None,
        Path(r"C:\Program Files\nodejs\node.exe") if os.name == "nt" else None,
    ]
    node = next((p for p in node_cands if p and p.is_file() and (os.name == "nt" or os.access(p, os.X_OK))), None)
    if node is not None:
        cmd += ["--js-runtimes", "node:" + str(node)]
    return cmd


def _check_files(directory):
    total, count = 0, 0
    for path in Path(directory).iterdir():
        try:
            if path.is_symlink():
                raise MediaError("content_error", "Unexpected symbolic link in extractor output")
            if not path.is_file():
                continue
            size = path.stat().st_size
        except FileNotFoundError:
            # yt-dlp atomically renames .part files while _check_files polls
            continue
        count += 1
        if count > 20:
            raise MediaError("content_error", "Unexpected extractor output files")
        total += size
        if path.suffix.lower() in {".vtt", ".srt", ".json3", ".part"} and size > MAX_CAPTION_BYTES:
            raise MediaError("output_limit", "Subtitle download exceeds 2 MiB")
    if total > MAX_TEMP_BYTES:
        raise MediaError("output_limit", "Extractor temporary output exceeds its size budget")


def _stop_process(proc):
    _subproc.stop_process_tree(proc)


def _run(cmd, directory, deadline):
    """Read both pipes incrementally so capture_output cannot grow unbounded."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MediaError("extractor_timeout", "Video operation exceeded its total time budget")
    try:
        rc, out_b, err_b = _subproc.run_bounded(
            cmd,
            cwd=str(directory),
            env=_environment(),
            timeout=remaining,
            max_stdout=MAX_STDOUT,
            max_stderr=MAX_STDERR,
            max_total=MAX_STDOUT + MAX_STDERR,
            poll_cb=lambda: _check_files(directory),
        )
        _check_files(directory)
        return rc, out_b, err_b
    except _subproc.BoundedSubprocessError as exc:
        if exc.kind == "unavailable":
            raise MediaError("dependency_missing", "Pinned yt-dlp could not be started") from None
        if exc.kind == "timeout":
            raise MediaError("extractor_timeout", "Video operation exceeded its total time budget") from None
        raise MediaError("output_limit", "Extractor stdout/stderr exceeds its size budget") from None


def _failure(returncode, stderr):
    if returncode:
        error = stderr.decode("utf-8", errors="replace")
        error = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", error)
        error = re.sub(r"https?://\S+", "[URL]", error)
        error = re.sub(r"(?i)\b(token|password|secret|cookie|authorization)\s*[:=]\s*\S+", r"\1=[REDACTED]", error)
        error = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", error).strip()[-800:]
        state = "rate_limited" if re.search(r"\b429\b|rate.?limit", error, re.I) else "extractor_failed"
        raise MediaError(state, f"yt-dlp exit {returncode}" + (": " + error if error else ""))


def _languages(data, field):
    values = data.get(field)
    return sorted(key for key in values if isinstance(key, str) and _LANGUAGE.fullmatch(key) and isinstance(values[key], list) and values[key]) if isinstance(values, dict) else []


def _track_signal(track):
    if not isinstance(track, dict):
        return None, None
    url = track.get("url")
    tlang = None
    kind = track.get("kind")
    if isinstance(url, str):
        with contextlib.suppress(Exception):
            parsed = urlsplit(url)
            qs = parse_qs(parsed.query)
            if "tlang" in qs:
                tlang = qs["tlang"][0]
            if "kind" in qs:
                kind = qs["kind"][0]
            if "ai_subtitle" in url or "ai-subtitle" in url:
                kind = "asr"
    if track.get("translated") or track.get("source") == "translated":
        tlang = tlang or "yes"
    if track.get("source") == "asr":
        kind = "asr"
    return kind, tlang


def _classify_tracks(tracks, automatic):
    if not isinstance(tracks, list) or not tracks:
        return "unknown"
    kinds = set()
    has_valid_url = False
    for tr in tracks:
        if isinstance(tr, dict):
            kind, tlang = _track_signal(tr)
            if tlang:
                kinds.add("translated")
            elif kind == "asr":
                kinds.add("asr")
            if isinstance(tr.get("url"), str) and tr.get("url").strip():
                has_valid_url = True
    if "translated" in kinds:
        return "translated"
    if "asr" in kinds:
        return "asr"
    if not has_valid_url:
        return "unknown"
    return "manual" if not automatic else "asr"


def _select_language(data, requested):
    normalized = requested.replace("_", "-").lower()
    base = normalized.split("-", 1)[0]
    candidates = []
    for field, automatic in (("subtitles", False), ("automatic_captions", True)):
        for language in _languages(data, field):
            key = language.replace("_", "-").lower()
            rank = 0 if key == normalized else 1 if key == base else 2 if "-" not in normalized and key.startswith(base + "-") else None
            if rank is not None:
                tracks = data.get(field, {}).get(language, [])
                track_kind = _classify_tracks(tracks, automatic)
                prio = 0 if track_kind == "manual" else 1 if track_kind == "asr" else 2 if track_kind == "translated" else 3
                candidates.append(((prio, rank), language, automatic, track_kind))
    if candidates:
        best = min(candidates)
        return best[1], best[2], best[3]
    raise MediaError("subtitles_unavailable", "No public subtitles match the requested language; no login or cookie fallback")


def _clock(value):
    parts = value.replace(",", ".").split(":")
    seconds = float(parts[-1])
    minutes = int(parts[-2])
    if minutes >= 60 or seconds >= 60:
        raise ValueError("Invalid subtitle timestamp")
    return (int(parts[0]) * 3600 if len(parts) == 3 else 0) + minutes * 60 + seconds


def _caption_text(value):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"<[^>\n]+>", "", value)
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def _cue(start, end, text):
    try:
        start, end = float(start), float(end)
    except (ValueError, TypeError, OverflowError):
        return None
    text = _caption_text(text)
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start or not text:
        return None
    return {"start": round(start, 3), "end": round(end, 3), "text": text}


def _parse_captions(raw, extension):
    text, cues = decode_text(raw), []
    if extension in {"vtt", "srt"}:
        lines, i = text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 0
        while i < len(lines):
            # VTT note/style/region blocks can contain strings resembling cues.
            if re.match(r"^(?:NOTE(?:\s|$)|STYLE\s*$|REGION\s*$)", lines[i]):
                i += 1
                while i < len(lines) and lines[i].strip():
                    i += 1
                continue
            match = _TIMING.match(lines[i])
            i += 1
            if not match:
                continue
            body = []
            while i < len(lines) and lines[i].strip() and not _TIMING.match(lines[i]):
                body.append(lines[i])
                i += 1
            try:
                cue = _cue(_clock(match[1]), _clock(match[2]), " ".join(body))
            except ValueError:
                cue = None
            if cue:
                cues.append(cue)
    elif extension == "json3":
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            raise MediaError("content_error", "Malformed JSON subtitle file") from None
        events = obj.get("events") if isinstance(obj, dict) else None
        if not isinstance(events, list):
            raise MediaError("content_error", "JSON subtitle schema mismatch")
        for event in events:
            if not isinstance(event, dict) or not isinstance(event.get("segs"), list):
                continue
            body = "".join(seg.get("utf8", "") for seg in event["segs"] if isinstance(seg, dict) and isinstance(seg.get("utf8", ""), str))
            try:
                start, duration = float(event["tStartMs"]) / 1000, float(event["dDurationMs"]) / 1000
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            cue = _cue(start, start + duration, body)
            if cue:
                cues.append(cue)
    else:
        raise MediaError("content_error", "Unsupported downloaded subtitle format")
    if not cues:
        raise MediaError("content_error", "Downloaded subtitles contain no valid timestamped text cues")
    cues.sort(key=lambda cue: (cue["start"], cue["end"]))
    deduplicated = []
    for cue in cues:
        if deduplicated and cue["text"] == deduplicated[-1]["text"] and cue["start"] <= deduplicated[-1]["end"]:
            deduplicated[-1]["end"] = max(cue["end"], deduplicated[-1]["end"])
        else:
            deduplicated.append(cue)
    return deduplicated


def _paginate(cues, max_chars, offset):
    parts, indexed, position = [], [], 0
    for cue in cues:
        if parts:
            parts.append("\n")
            position += 1
        start = position
        parts.append(cue["text"])
        position += len(cue["text"])
        indexed.append((start, position, cue))
    full = "".join(parts)
    stop = min(len(full), offset + max_chars)
    page = []
    for start, end, cue in indexed:
        if start < stop and end > offset:
            sliced = cue["text"][max(0, offset - start):min(end, stop) - start]
            page.append({**cue, "text": sliced, "char_start": max(start, offset),
                         "char_end": min(end, stop), "partial": offset > start or stop < end})
    return {"text": full[offset:stop], "cues": page, "total_chars": len(full),
            "offset": offset, "next_offset": stop if stop < len(full) else None,
            "cue_count": len(cues), "truncated": offset > 0 or stop < len(full)}


def _metadata(data, platform, target):
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not isinstance(data.get("title"), str) or not data["id"] or not data["title"] or data.get("_type") in {"playlist", "multi_video"}:
        raise MediaError("content_error", "Expected single-video metadata with id/title")
    result = {key: data.get(key) if isinstance(data.get(key), str) else None for key in ("id", "title", "uploader", "uploader_id", "upload_date")}
    for key in ("duration", "timestamp"):
        value = data.get(key)
        result[key] = value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else None
    result.update(platform=platform, channel=data.get("channel") if isinstance(data.get("channel"), str) and data["channel"] else result["uploader"],
                  description=data["description"][:24000] if isinstance(data.get("description"), str) else "", webpage_url=target)
    timestamp = result["timestamp"]
    if timestamp is not None:
        with contextlib.suppress(ValueError, OverflowError, OSError):
            result["published"] = dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).isoformat()
    return result


def video(url: str, *, validate_url, center, subtitles=False, language="en", max_chars=24000, offset=0, timeout=None, deadline=None) -> dict:
    """Get public metadata or download a selected timestamped caption track."""
    start = time.monotonic()
    budget = CAPTION_SECONDS if subtitles else METADATA_SECONDS
    computed_deadline = start + budget
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise MediaError("rejected", "timeout must be a positive finite number of seconds")
        computed_deadline = min(computed_deadline, start + float(timeout))
    if deadline is not None:
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
            raise MediaError("rejected", "deadline must be a finite numeric timestamp")
        computed_deadline = min(computed_deadline, float(deadline))
    deadline = computed_deadline
    if time.monotonic() >= deadline:
        raise MediaError("extractor_timeout", "Video operation exceeded its total time budget")

    source, _ = validate_url(url)
    platform, target = _video_target(source)
    # Canonicalization discards irrelevant query parameters before delegation.
    # Validate the canonical host too (mobile and short YouTube URLs may differ).
    validate_url(target)
    if not isinstance(language, str) or not _LANGUAGE.fullmatch(language) or language.lower() == "all":
        raise MediaError("rejected", "Subtitle language must be a language tag, such as en or zh-CN")
    if type(max_chars) is not int or not 1 <= max_chars <= 240000 or type(offset) is not int or offset < 0:
        raise MediaError("rejected", "max_chars must be 1..240000 and offset must be a nonnegative integer")
    if time.monotonic() >= deadline:
        raise MediaError("extractor_timeout", "Video operation exceeded its total time budget")
    base = _command(center)
    with tempfile.TemporaryDirectory(prefix="cap-video-", ignore_cleanup_errors=True) as temporary:
        code, raw, stderr = _run(base + ["--dump-single-json", "--", target], temporary, deadline)
        _failure(code, stderr)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise MediaError("content_error", "Extractor returned malformed video metadata JSON") from None
        metadata = _metadata(data, platform, target)
        envelope = {"state": "read_ok", "url": source, "data": metadata,
                    "subtitle_languages": _languages(data, "subtitles"),
                    "automatic_caption_languages": _languages(data, "automatic_captions"),
                    "note": _NOTE + " Metadata and language listings do not prove subtitle retrieval."}
        if not subtitles:
            return envelope
        selected, automatic, track_kind = _select_language(data, language)
        # Reuse the bounded metadata, avoiding a second video extraction. The
        # subtitle URLs/inline caption data remain in a private temporary file.
        selected_data = dict(data)
        selected_data.pop("requested_subtitles", None)
        selected_data["subtitles"] = {} if automatic else {selected: data["subtitles"][selected]}
        selected_data["automatic_captions"] = {selected: data["automatic_captions"][selected]} if automatic else {}
        info = Path(temporary) / "metadata.json"
        info.write_text(json.dumps(selected_data, ensure_ascii=False), encoding="utf-8")
        info.chmod(0o600)
        _check_files(temporary)
        caption_cmd = base + ["--quiet", "--no-simulate", "--write-subs", "--write-auto-subs",
                             "--sub-langs", "^" + re.escape(selected) + "$", "--sub-format", "vtt/srt/json3",
                             "--limit-rate", "512K", "--output", str(Path(temporary) / "captions.%(ext)s"),
                             "--load-info-json", str(info)]
        code, _, stderr = _run(caption_cmd, temporary, deadline)
        _failure(code, stderr)
        caption = next((Path(temporary) / f"captions.{selected}.{ext}" for ext in ("vtt", "srt", "json3")
                        if (Path(temporary) / f"captions.{selected}.{ext}").is_file()), None)
        if caption is None:
            raise MediaError("subtitles_unavailable", "yt-dlp did not produce a subtitle file; a language listing is insufficient")
        if caption.is_symlink() or caption.stat().st_size > MAX_CAPTION_BYTES:
            raise MediaError("output_limit", "Downloaded subtitle file is unsafe or exceeds 2 MiB")
        cues = _parse_captions(caption.read_bytes(), caption.suffix[1:])
        envelope.update(state="captions", language=selected, selected_language=selected,
                        requested_language=language, track_kind=track_kind,
                        automatic=automatic, subtitle_format=caption.suffix[1:],
                        note=_NOTE + " Timestamped cues parsed from the downloaded subtitle file.",
                        **_paginate(cues, max_chars, offset))
        return envelope
