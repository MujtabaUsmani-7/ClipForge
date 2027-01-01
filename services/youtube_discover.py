"""Find popular Creative Commons licensed videos on YouTube.

Uses only the official YouTube Data API v3 (the same API the publishing
feature already uses). A video is returned only when the API reports its
license as ``creativeCommon``; the app never labels a video "copyright free".

Creative Commons is not the same as public domain:
  * most CC videos require credit (and a link to the licence),
  * the licence can be changed by the uploader,
  * music, clips or logos inside the video may have separate terms.

Searches are cached for a few minutes so opening the page repeatedly does
not keep spending the project's daily YouTube API quota.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import config
from services import views_engine, youtube_auth
from services.attribution import build_description

API_BASE = "https://www.googleapis.com/youtube/v3"
CC_LICENSE = "creativeCommon"
CC_LABEL = "Creative Commons Attribution (reuse allowed with credit)"
WINDOWS = {"30d": 30, "90d": 90, "365d": 365, "any": None}
DURATIONS = {"any": "", "short": "short", "medium": "medium", "long": "long"}
SORTS = ("rising", "views")            # "rising" = views/hour + views vs channel size + freshness
MIN_VIEW_CHOICES = (0, 100_000, 250_000, 500_000, 1_000_000, 5_000_000)
MAX_RESULTS = 24
CACHE_TTL_SECONDS = 600
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TAG_WORD = re.compile(r"[A-Za-z][A-Za-z0-9']{3,}")
_STOPWORDS = {
    "about", "after", "again", "also", "been", "before", "being", "best", "from",
    "have", "here", "into", "just", "more", "most", "only", "other", "over", "really",
    "some", "that", "their", "them", "then", "there", "these", "they", "this", "those",
    "very", "what", "when", "where", "which", "while", "with", "without", "would",
    "your", "yours", "video", "videos", "youtube", "shorts", "short", "clip", "clips",
    "official", "full", "new", "how", "why", "the", "and", "for", "you", "are", "was",
    "were", "will", "can", "not", "but", "all", "its", "his", "her", "our", "out",
    "one", "two", "get", "got", "make", "made", "watch", "like", "free",
}


class DiscoverError(RuntimeError):
    """A clear message that can be shown in the finder."""


def _clean(text, limit):
    return _CONTROL.sub(" ", str(text or "")).strip()[:limit]


def _compact(number):
    """1234567 -> '1.2M' (same style as YouTube's own counters)."""
    try:
        n = int(number)
    except (TypeError, ValueError):
        return "0"
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            value = n / size
            text = f"{value:.1f}".rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    return str(n)


def format_views(number):
    return f"{_compact(number)} views"


def _iso_duration_seconds(value):
    """Convert an ISO-8601 duration such as PT1M20S to seconds."""
    match = re.match(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$", str(value or ""))
    if not match:
        return 0
    days, hours, minutes, seconds = match.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)


def _hashtags(title, channel=""):
    tags, seen = [], set()
    for word in _TAG_WORD.findall(title or ""):
        key = word.lower()
        if key in _STOPWORDS or key in seen:
            continue
        seen.add(key)
        tags.append("#" + (word[:1].upper() + word[1:].lower()))
        if len(tags) >= 3:
            break
    for fixed in ("#CreativeCommons", "#Shorts"):
        if fixed.lower() not in seen:
            tags.append(fixed)
            seen.add(fixed.lower())
    return tags


def _caption_for(item):
    first = _clean(item.get("title"), 110) or "Creative Commons video"
    channel = _clean(item.get("channel"), 80) or "the original creator"
    return (f"{first}\n"
            f"By {channel} · {item['view_label']} on YouTube.\n"
            "Creative Commons licensed — reused with credit.\n"
            f"Original: {item['url']}\n"
            + " ".join(item.get("hashtags") or []))


def _description_for(item):
    attr = {"creator": item["channel"], "title": item["title"], "source_url": item["url"],
            "license": CC_LICENSE}
    text = build_description(attr)
    tags = item.get("hashtags") or []
    return text + ("\n\n" + " ".join(tags) if tags else "")


def normalize_video(video, min_views=100_000):
    """Return one safe result card, or None when the video does not qualify."""
    if not isinstance(video, dict):
        return None
    snippet = video.get("snippet") or {}
    stats = video.get("statistics") or {}
    content = video.get("contentDetails") or {}
    status = video.get("status") or {}
    # YouTube Data API v3 reports the licence in status.license ("creativeCommon"
    # or "youtube"), NOT in contentDetails. contentDetails only holds duration,
    # caption flag and similar technical fields.
    if status.get("license") != CC_LICENSE:
        return None
    if snippet.get("liveBroadcastContent") not in (None, "none"):
        return None
    if status.get("privacyStatus") not in (None, "public"):
        return None
    if status.get("embeddable") is False:        # a source that cannot be embedded is not a usable clip source
        return None
    try:
        views = int(stats.get("viewCount") or 0)
    except (TypeError, ValueError):
        return None
    if views < int(min_views):
        return None
    seconds = _iso_duration_seconds(content.get("duration"))
    if seconds < config.MIN_VIDEO_SECONDS or seconds > config.MAX_VIDEO_HOURS * 3600:
        return None
    video_id = str(video.get("id") or "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{11}$", video_id):
        return None
    thumbs = snippet.get("thumbnails") or {}
    thumb = ""
    for size in ("maxres", "high", "medium", "default"):
        url = (thumbs.get(size) or {}).get("url")
        if url:
            thumb = url
            break
    title = _clean(snippet.get("title"), 180) or "Untitled video"
    channel = _clean(snippet.get("channelTitle"), 100) or "Unknown creator"
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        likes = int(stats.get("likeCount") or 0)
    except (TypeError, ValueError):
        likes = 0
    try:
        comments = int(stats.get("commentCount") or 0)
    except (TypeError, ValueError):
        comments = 0
    item = {
        "video_id": video_id,
        "url": url,
        "title": title,
        "channel": channel,
        "channel_id": _clean(snippet.get("channelId"), 64),
        "published_at": _clean(snippet.get("publishedAt"), 40),
        "thumbnail": thumb,
        "duration_seconds": int(round(seconds)),
        "view_count": views,
        "view_label": format_views(views),
        "like_count": likes,
        "comment_count": comments,
        "license": CC_LICENSE,
        "license_label": CC_LABEL,
        "has_captions": bool(content.get("caption") is True or str(content.get("caption")).lower() == "true"),
        "embeddable": bool(status.get("embeddable", True)),
        "hashtags": _hashtags(title, channel),
    }
    item["caption"] = _caption_for(item)
    item["description"] = _description_for(item)
    risk = views_engine.classify_risk(title)
    item["risk"] = risk["label"]
    item["risk_reason"] = risk["reason"]
    return item


def filter_videos(videos, min_views=100_000, limit=MAX_RESULTS):
    """Keep qualifying CC videos, highest views first."""
    items = []
    for video in videos or []:
        item = normalize_video(video, min_views)
        if item is not None:
            items.append(item)
    items.sort(key=lambda x: x["view_count"], reverse=True)
    return items[:max(1, int(limit))]


# ------------------------------------------------------------------ credentials
def auth_mode():
    """'api_key', 'oauth' or 'none' (never returns the secret itself)."""
    if getattr(config, "YOUTUBE_API_KEY", ""):
        return "api_key"
    try:
        st = youtube_auth.status()
    except Exception:
        return "none"
    if st.get("connected") and "https://www.googleapis.com/auth/youtube.readonly" in (st.get("scopes") or []):
        return "oauth"
    return "none"


def status(existing=None):
    if getattr(config, "YOUTUBE_API_KEY", ""):
        return {"ok": True, "ready": True, "mode": "api_key",
                "message": "Searching with the YouTube API key set on this computer."}
    try:
        st = existing if isinstance(existing, dict) else youtube_auth.status()
    except Exception as exc:
        return {"ok": True, "ready": False, "mode": "none",
                "message": f"Could not check YouTube: {exc}"}
    scopes = st.get("scopes") or []
    if st.get("connected") and "https://www.googleapis.com/auth/youtube.readonly" in scopes:
        return {"ok": True, "ready": True, "mode": "oauth",
                "message": "Searching with your connected YouTube account."}
    # A connection with only upload permission cannot search; tell the user how to fix it.
    if st.get("connected"):
        message = ("The YouTube connection is missing read permission. Open Settings → YouTube, "
                   "disconnect, then connect again and accept all permissions.")
    elif st.get("needs_reconnect") or st.get("error"):
        message = ("Your YouTube connection has expired. Open Settings → YouTube and press "
                   "Connect YouTube again to search Creative Commons videos.")
    elif st.get("configured"):
        message = "Connect your YouTube channel in Settings → YouTube to search Creative Commons videos."
    else:
        message = ("Set up YouTube in Settings → YouTube first, or add a YouTube Data API key as "
                   "YOUTUBE_API_KEY in config.py (or the environment).")
    return {"ok": True, "ready": False, "mode": "none", "message": message}


def _api_get(resource, params):
    mode = auth_mode()
    if mode == "api_key":
        query = dict(params)
        query["key"] = config.YOUTUBE_API_KEY
        url = API_BASE + "/" + resource.lstrip("/") + "?" + urllib.parse.urlencode(query)
        return _http_json(url)
    if mode == "oauth":
        try:
            return youtube_auth.api_get(resource, params)
        except youtube_auth.YouTubeError as exc:
            raise DiscoverError(str(exc)) from exc
    raise DiscoverError(status().get("message") or "YouTube is not connected.")


def _http_json(url, timeout=30):
    request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "ClipForge/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        message = raw
        try:
            parsed = json.loads(raw)
            message = ((parsed.get("error") or {}).get("message") or raw)
        except (ValueError, AttributeError):
            pass
        lower = str(message).lower()
        if exc.code == 403 and "quota" in lower:
            raise DiscoverError("YouTube's daily API quota is used up for this Google Cloud project. "
                                "Try again tomorrow.") from exc
        if exc.code == 400 and ("api key" in lower or "keyinvalid" in lower or "key invalid" in lower):
            raise DiscoverError("YouTube rejected the API key. Check YOUTUBE_API_KEY in config.py.") from exc
        if exc.code == 403 and "api key" in lower:
            raise DiscoverError("YouTube rejected the API key. Check YOUTUBE_API_KEY in config.py.") from exc
        raise DiscoverError(f"YouTube returned HTTP {exc.code}: {_clean(message, 240)}") from exc
    except urllib.error.URLError as exc:
        raise DiscoverError(f"Could not reach YouTube: {exc.reason}") from exc
    except TimeoutError as exc:
        raise DiscoverError("YouTube took too long to answer. Please try again.") from exc
    try:
        return json.loads(raw) if raw else {}
    except ValueError as exc:
        raise DiscoverError("YouTube returned an unexpected answer.") from exc


def _clean_params(query, min_views, window, duration, max_results, sort="rising"):
    q = _clean(query, 80)
    try:
        min_views = int(min_views)
    except (TypeError, ValueError):
        raise DiscoverError("Minimum views must be a whole number.")
    if min_views < 0:
        raise DiscoverError("Minimum views cannot be negative.")
    if window not in WINDOWS:
        raise DiscoverError("Choose a valid time window (30 days, 90 days, a year, or any time).")
    if duration not in DURATIONS:
        raise DiscoverError("Choose a valid video length.")
    if sort not in SORTS:
        raise DiscoverError("Choose a valid ranking (rising or most viewed).")
    try:
        max_results = min(MAX_RESULTS, max(1, int(max_results)))
    except (TypeError, ValueError):
        max_results = 18
    return q, min_views, window, duration, max_results, sort


def _fetch_channels(channel_ids):
    """Channel sizes for views-vs-channel-size ranking (1 quota unit per 50 channels)."""
    ids = [cid for cid in dict.fromkeys(channel_ids) if re.match(r"^[A-Za-z0-9_-]{10,64}$", cid or "")]
    channels = {}
    for i in range(0, len(ids), 50):
        data = _api_get("channels", {"part": "snippet,statistics", "id": ",".join(ids[i:i + 50])})
        channels.update(views_engine.parse_channels(data))
    return channels


def search(query="", min_views=100_000, window="90d", duration="any", max_results=18, sort="rising"):
    """Find Creative Commons source videos and score them as rising clips.

    Ranking is by rising score (views/hour, views relative to channel size and
    freshness) unless ``sort="views"`` is passed. Each card carries rising
    metrics, a heuristic risk check and a suggested caption/description. Hooks
    are only added when transcript or frame evidence is available. Results are
    cached briefly to protect quota.
    """
    q, min_views, window, duration, max_results, sort = _clean_params(
        query, min_views, window, duration, max_results, sort)
    auth = auth_mode()
    if auth == "none":
        raise DiscoverError(status().get("message") or "YouTube is not connected.")
    cache_key = json.dumps({"q": q.lower(), "min_views": min_views, "window": window,
                            "duration": duration, "max": max_results, "sort": sort}, sort_keys=True)
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        return json.loads(json.dumps(cached[1]))

    params = {
        "part": "snippet", "type": "video", "videoLicense": CC_LICENSE,
        "order": "viewCount", "maxResults": 50, "safeSearch": "moderate",
        "videoEmbeddable": "true",
    }
    if q:
        params["q"] = q
        params["relevanceLanguage"] = "en"
    days = WINDOWS[window]
    if days:
        cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
        params["publishedAfter"] = cutoff.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if DURATIONS[duration]:
        params["videoDuration"] = DURATIONS[duration]

    found = _api_get("search", params)
    ids = []
    for entry in found.get("items") or []:
        vid = ((entry or {}).get("id") or {}).get("videoId")
        if vid and re.match(r"^[A-Za-z0-9_-]{11}$", vid) and vid not in ids:
            ids.append(vid)
    items = []
    channel_note = ""
    if ids:
        details = _api_get("videos", {"part": "snippet,statistics,contentDetails,status",
                                      "id": ",".join(ids[:50])})
        # Rank every qualifying candidate before cutting to the result limit.
        candidates = filter_videos(details.get("items") or [], min_views, 50)
        channels = {}
        if candidates:
            try:
                channels = _fetch_channels([c.get("channel_id") for c in candidates])
            except Exception as exc:           # quota / permissions: still show the cards
                channel_note = f"Channel sizes are unavailable right now ({_clean(str(exc), 140)})."
        stamp = time.time()
        for item in candidates:
            views_engine.enrich_item(item, channels.get(item.get("channel_id")), stamp)
        if sort == "rising":
            candidates.sort(key=lambda x: (x.get("rise_score") or 0, x.get("view_count") or 0), reverse=True)
        else:
            candidates.sort(key=lambda x: x.get("view_count") or 0, reverse=True)
        items = candidates[:max_results]
    result = {"ok": True, "items": items, "count": len(items), "query": q,
              "min_views": min_views, "window": window, "duration": duration, "sort": sort,
              "channel_note": channel_note,
              "min_views_label": format_views(min_views) if min_views else "any views",
              "cached": False}
    with _CACHE_LOCK:
        if len(_CACHE) > 64:
            _CACHE.clear()
        _CACHE[cache_key] = (now, json.loads(json.dumps(result)))
    return result


def clear_cache():
    with _CACHE_LOCK:
        _CACHE.clear()
