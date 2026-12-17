"""Try YouTube's own captions before running local speech recognition.

Captions are faster than Whisper and need no model download. They are only a
best-effort shortcut: if YouTube has none, or the request is blocked, the normal
local transcription runs instead. Auto-generated captions use the json3 format,
which contains per-word timings, so karaoke subtitles still work.
"""
from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path

import config
from services import youtube_fetch

TIME_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
TAG_RE = re.compile(r"<[^>]+>")
WORD_RE = re.compile(r"\S+")


def _seconds(text: str) -> float:
    match = TIME_RE.search(text or "")
    if not match:
        return 0.0
    hours, minutes, seconds, frac = match.groups()
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(frac.ljust(3, "0")[:3]) / 1000


def _split_words(text: str, start: float, end: float) -> list:
    parts = WORD_RE.findall(html.unescape(TAG_RE.sub(" ", text or "")))
    # Auto-captions often put "." or "," in their own segment. Attach it to the
    # previous word so subtitles read naturally ("world." not "world .").
    merged = []
    for part in parts:
        if merged and re.fullmatch(r"[^\w\s]+", part):
            merged[-1] += part
        else:
            merged.append(part)
    if not merged:
        return []
    span = max(0.01, end - start) / len(merged)
    return [{"start": round(start + i * span, 2), "end": round(start + (i + 1) * span, 2),
             "word": " " + part} for i, part in enumerate(merged)]


def _parse_json3(data: dict) -> list:
    segments = []
    for event in data.get("events") or []:
        segs = event.get("segs") or []
        start_ms = float(event.get("tStartMs") or 0)
        duration_ms = float(event.get("dDurationMs") or 0)
        words = []
        for index, seg in enumerate(segs):
            text = (seg.get("utf8") or "").replace("\n", " ").strip()
            if not text:
                continue
            offset = seg.get("tOffsetMs")
            if offset is None:
                offset = start_ms + duration_ms * index / max(1, len(segs))
            else:
                offset = start_ms + float(offset)
            next_offset = None
            for later in segs[index + 1:]:
                if later.get("tOffsetMs") is not None and (later.get("utf8") or "").strip():
                    next_offset = start_ms + float(later["tOffsetMs"])
                    break
            end_ms = next_offset if next_offset is not None else start_ms + duration_ms
            if end_ms <= offset:
                end_ms = offset + max(80.0, duration_ms / max(1, len(segs)))
            words.extend(_split_words(text, offset / 1000.0, end_ms / 1000.0))
        if not words:
            continue
        segments.append({"start": round(words[0]["start"], 2), "end": round(words[-1]["end"], 2),
                         "text": "".join(w["word"] for w in words).strip(), "words": words})
    return segments


def _parse_vtt(text: str) -> list:
    segments = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = [line for line in block.split("\n") if line.strip()]
        if not lines or "-->" not in " ".join(lines[:3]):
            continue
        timing = next((line for line in lines if "-->" in line), "")
        try:
            left, right = timing.split("-->", 1)
            start, end = _seconds(left), _seconds(right.split()[0])
        except ValueError:
            continue
        body = "\n".join(line for line in lines if line != timing and not line.strip().isdigit())
        words = _split_words(body, start, end)
        if words:
            segments.append({"start": round(start, 2), "end": round(end, 2),
                             "text": "".join(w["word"] for w in words).strip(), "words": words})
    return segments


def fetch(video_id: str, work_dir, language: str = ""):
    """Return a transcript dict from YouTube captions, or None when unavailable."""
    if not youtube_fetch.VIDEO_ID_RE.match(video_id or "") or not youtube_fetch.is_available():
        return None
    try:
        import yt_dlp
    except ImportError:
        return None

    folder = Path(work_dir) / "captions"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("caption.*"):
        old.unlink(missing_ok=True)
    requested = str(language or "").strip()
    base = {
        "outtmpl": str(folder / "caption.%(language)s.%(ext)s"),
        "skip_download": True, "quiet": True, "no_warnings": True, "noprogress": True,
        "noplaylist": True, "socket_timeout": 30, "retries": 2, "overwrites": True,
    }
    ffmpeg = youtube_fetch._ffmpeg_dir()
    if ffmpeg:
        base["ffmpeg_location"] = ffmpeg
        path = os.environ.get("PATH", "")
        if ffmpeg.lower() not in path.lower():
            os.environ["PATH"] = ffmpeg + os.pathsep + path
    url = f"https://www.youtube.com/watch?v={video_id}"

    try:
        with yt_dlp.YoutubeDL(base) as ydl:
            info = ydl.extract_info(url, download=False)
        manual = info.get("subtitles") or {}
        auto = info.get("automatic_captions") or {}
        spoken = str(info.get("language") or "").split("-")[0].lower()
        choices = [requested, spoken, "en"] if requested else [spoken, "en"]
        lang = next((code for code in choices if code and (code in manual or code in auto)), None)
        if not lang:
            available = list(manual) or list(auto)
            lang = next((code for code in available if code and not code.startswith("live_chat")), None)
        if not lang:
            return None
        options = {**base, "writesubtitles": True, "writeautomaticsub": True,
                   "subtitleslangs": [lang], "subtitlesformat": "json3/vtt/best"}
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
    except Exception as exc:
        message = " ".join(str(exc or "").split())[:200]
        print(f"[captions] YouTube captions unavailable, using local speech instead: {message}")
        return None

    files = sorted(folder.glob("caption.*"))
    if not files:
        return None
    chosen = next((p for p in files if p.suffix.lower() == ".json3"), files[0])
    try:
        raw = chosen.read_text(encoding="utf-8", errors="replace")
        segments = _parse_json3(json.loads(raw)) if chosen.suffix.lower() == ".json3" else _parse_vtt(raw)
    except (OSError, ValueError, TypeError):
        segments = []
    finally:
        for path in files:
            try:
                path.unlink()
            except OSError:
                pass
    if not segments:
        return None
    total = sum(len(seg["words"]) for seg in segments)
    if total < 25:
        return None
    return {"language": lang, "language_probability": 1.0,
            "language_forced": bool(requested), "language_low_confidence": False,
            "segments": segments, "source": "youtube_captions",
            "model": "YouTube captions", "language_requested": requested}
