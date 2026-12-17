"""YouTube link helpers for previews.

This module ONLY uses public, official information:
  * the video ID found inside the link,
  * YouTube's public oEmbed endpoint (title + channel name),
  * YouTube's public thumbnail address and official embed player.

Downloading a video for clipping is handled separately by youtube_fetch.py and
only runs after the user confirms they own the video or have permission.
"""
import json
import re
import urllib.parse
import urllib.request

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


class YouTubeURLError(ValueError):
    """Raised when a link is not a recognised YouTube video link."""


def parse_youtube_url(raw_url: str) -> str:
    """Return the 11-character video ID or raise YouTubeURLError."""
    raw_url = (raw_url or "").strip()
    if not raw_url:
        raise YouTubeURLError("Please paste a YouTube link first.")
    if len(raw_url) > 300:
        raise YouTubeURLError("That link is too long to be a YouTube link.")
    if "://" not in raw_url:
        raw_url = "https://" + raw_url

    try:
        parsed = urllib.parse.urlparse(raw_url)
    except ValueError:
        raise YouTubeURLError("That does not look like a valid link.")

    if parsed.scheme not in ("http", "https"):
        raise YouTubeURLError("Only http/https links are supported.")

    host = (parsed.hostname or "").lower()
    path_parts = [p for p in parsed.path.split("/") if p]
    video_id = None

    if host == "youtu.be":
        video_id = path_parts[0] if path_parts else None
    elif host in YOUTUBE_HOSTS:
        if parsed.path == "/watch":
            video_id = urllib.parse.parse_qs(parsed.query).get("v", [None])[0]
        elif len(path_parts) >= 2 and path_parts[0] in ("live", "embed", "shorts", "v"):
            video_id = path_parts[1]
    else:
        raise YouTubeURLError("This is not a YouTube link.")

    if not video_id or not VIDEO_ID_RE.match(video_id):
        raise YouTubeURLError(
            "Could not find a video ID. Supported: youtube.com/watch?v=, "
            "youtu.be/, youtube.com/live/, youtube.com/embed/."
        )
    return video_id


def fetch_metadata(video_id: str) -> dict:
    """Return title/channel from the public oEmbed endpoint (best effort)."""
    result = {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "embed_url": f"https://www.youtube.com/embed/{video_id}",
        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "title": None,
        "channel": None,
        "metadata_available": False,
    }
    oembed = ("https://www.youtube.com/oembed?format=json&url="
              + urllib.parse.quote(result["url"], safe=""))
    try:
        req = urllib.request.Request(oembed, headers={"User-Agent": "VideoClipper/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        result["title"] = data.get("title")
        result["channel"] = data.get("author_name")
        result["metadata_available"] = bool(result["title"])
    except Exception:
        # No internet, private video, or YouTube refused: we still show the embed.
        pass
    return result
