"""Credit + disclaimer text for the description of every generated clip.

This is a plain TEMPLATE to help you credit the original creator honestly.
It is not legal advice and does not give you the right to reuse someone's video.
"""
import re
import urllib.parse

from services.youtube_metadata import YouTubeURLError, parse_youtube_url

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AttributionError(ValueError):
    pass


def _clean(text, limit):
    return _CONTROL.sub(" ", (text or "")).strip()[:limit]


def normalize_source_url(raw: str) -> str:
    """Return a clean http(s) URL (YouTube links are normalised), or '' if empty."""
    raw = _clean(raw, 300)
    if not raw:
        return ""
    try:
        return f"https://www.youtube.com/watch?v={parse_youtube_url(raw)}"
    except YouTubeURLError:
        pass
    candidate = raw if "://" in raw else "https://" + raw
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "." not in parsed.hostname:
        raise AttributionError("The original video link is not a valid web address.")
    return candidate


def clean_attribution(data: dict) -> dict:
    """Validate what the user typed. Creator name is required."""
    data = data or {}
    creator = _clean(data.get("creator"), 100)
    if not creator:
        raise AttributionError("Please enter the original creator or channel name so we can credit them.")
    return {
        "creator": creator,
        "title": _clean(data.get("title"), 150),
        "source_url": normalize_source_url(data.get("source_url", "")),
        "permission": bool(data.get("permission")),
        # Only the official Creative Commons licence marker is carried through.
        # It adds licence wording to the description; it never replaces permission.
        "license": "creativeCommon" if data.get("license") == "creativeCommon" else "",
    }


def _timestamp_url(url: str, start_seconds):
    if start_seconds is None or "youtube.com/watch" not in url:
        return url
    return f"{url}&t={int(start_seconds)}s"


def build_description(attr: dict, start_seconds=None, hook: str = "") -> str:
    """Return the ready-to-paste description for one clip."""
    creator = attr["creator"]
    lines = []
    hook = _clean(hook, 160)
    if hook:
        lines.append(hook)
        lines.append("")
    title = attr.get("title")
    lines.append(f"Clip from \"{title}\" by {creator}." if title else f"Clip from a video by {creator}.")
    if attr.get("source_url"):
        lines.append(f"Watch the full video: {_timestamp_url(attr['source_url'], start_seconds)}")
    lines.append(f"Credit: {creator}.")
    if attr.get("license") == "creativeCommon":
        lines.append("License: Creative Commons Attribution (CC BY). The original video is marked as "
                     "Creative Commons licensed on YouTube and is reused here with credit to "
                     f"{creator}. Follow the licence terms and link back to the original video.")
        lines.append("The licence can be changed or removed by the uploader at any time, and music, "
                     "clips or logos inside the video may not be covered by that licence.")
    lines.append("")
    lines.append(f"Disclaimer: This clip is a short excerpt of content created by {creator}. "
                 f"All rights to the original video belong to {creator}. "
                 "This account is not affiliated with or endorsed by the original creator. "
                 "If you are the owner and want this clip removed, please contact us and it will be taken down.")
    return "\n".join(lines)
