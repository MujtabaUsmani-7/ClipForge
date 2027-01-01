"""Views Engine: growth tools built on top of the Creative Commons finder.

Contains:
  * rising-clip scoring (views per hour, views relative to channel size, freshness)
  * hook generator and suggested commentary script
  * repeatable series builder (stored in views/views.json)
  * originality meter (voice, edits, text, comparison)
  * monetisation tracker (subscribers / views still needed, days left, formats)

The YouTube calls here are read-only and cached briefly to protect API quota.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import re
import threading
import time
import uuid
from pathlib import Path

import config
from services import commentary, youtube_auth
from services.attribution import build_description

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_STOPWORDS = {
    "about", "after", "again", "also", "been", "before", "being", "best", "from",
    "have", "here", "into", "just", "more", "most", "only", "other", "over", "really",
    "some", "that", "their", "them", "then", "there", "these", "they", "this", "those",
    "very", "what", "when", "where", "which", "while", "with", "without", "would",
    "your", "yours", "video", "videos", "youtube", "shorts", "short", "clip", "clips",
    "official", "full", "new", "how", "why", "the", "and", "for", "you", "are", "was",
    "were", "will", "can", "not", "but", "all", "its", "his", "her", "our", "out",
    "one", "two", "get", "got", "make", "made", "watch", "like", "free", "part",
}
_TAG_WORD = re.compile(r"[A-Za-z][A-Za-z0-9']{3,}")

# ------------------------------------------------------------------ small helpers
def _clean(text, limit):
    return _CONTROL.sub(" ", str(text or "")).strip()[:limit]


def compact_number(number):
    try:
        n = int(round(float(number)))
    except (TypeError, ValueError):
        return "0"
    if n < 0:
        return "-" + compact_number(-n)
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            value = n / size
            text = f"{value:.1f}".rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    return str(n)


def _safe_int(value):
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_iso(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _age_label(seconds):
    if seconds is None:
        return ""
    if seconds < 3600:
        return "under an hour ago"
    hours = seconds / 3600
    if hours < 48:
        h = int(round(hours))
        return f"{h} hour{'s' if h != 1 else ''} ago"
    days = seconds / 86400
    if days < 60:
        d = int(round(days))
        return f"{d} day{'s' if d != 1 else ''} ago"
    months = days / 30.44
    if months < 24:
        return f"{int(round(months))} month{'s' if int(round(months)) != 1 else ''} ago"
    years = days / 365.25
    return f"{years:.1f} year{'s' if years >= 1.95 else ''} ago"


# ------------------------------------------------------------------ result risk check
# Results that look like cartoons, film/TV scenes, sports, music videos,
# "full episode" titles or compilations are flagged as "High risk".
RISK_HIGH_TERMS = ("cartoon", "anime", "film", "tv", "series", "sports", "match",
                   "music video", "full episode", "compilation")
RISK_CHECK_TERMS = ("clip", "snippet", "excerpt", "part", "recap", "episode",
                    "ad", "advert", "advertisement", "promo", "promotion", "promotional",
                    "sponsored", "commercial", "trailer")


def _risk_term_in(text, term):
    if " " in term:
        return term in text
    if term.endswith("s"):
        return re.search(r"\b" + re.escape(term) + r"\b", text) is not None
    return re.search(r"\b" + re.escape(term) + r"s?\b", text) is not None


def classify_risk(title: str = "", description: str = "") -> dict:
    """Label a result as "No warning found (not verified)", "Check carefully" or "High risk".

    The labels are warnings only; "No warning found (not verified)" still needs checking.
    """
    text = f"{title or ''} {description or ''}".lower()
    high = sorted({t for t in RISK_HIGH_TERMS if _risk_term_in(text, t)})
    if high:
        return {"label": "High risk", "reason": "it looks like " + " or ".join(high)}
    promo_terms = {"ad", "advert", "advertisement", "promo", "promotion", "promotional", "sponsored", "commercial", "trailer"}
    check = sorted({t for t in RISK_CHECK_TERMS if _risk_term_in(text, t)})
    if check:
        promo = [t for t in check if t in promo_terms]
        deriv = [t for t in check if t not in promo_terms]
        reasons = []
        if promo:
            reasons.append("it may be an advert/promo (" + " or ".join(promo) + ")")
        if deriv:
            reasons.append("it may be a derivative work (" + " or ".join(deriv) + ")")
        return {"label": "Check carefully", "reason": "; ".join(reasons)}
    return {"label": "No warning found (not verified)", "reason": ""}


# ------------------------------------------------------------------ rising clips
def parse_channels(payload):
    """Turn a channels.list response into {channel_id: stats}."""
    out = {}
    for item in (payload or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "")
        if not cid:
            continue
        stats = item.get("statistics") or {}
        out[cid] = {
            "title": _clean((item.get("snippet") or {}).get("title"), 100),
            "subscriber_count": _safe_int(stats.get("subscriberCount")),   # None when hidden
            "view_count": _safe_int(stats.get("viewCount")),
            "video_count": _safe_int(stats.get("videoCount")),
        }
    return out


def rising_metrics(item, channel=None, now=None):
    """Add views/hour, views vs channel size and a freshness-weighted rise score."""
    now_ts = time.time() if now is None else float(now)
    views = int(item.get("view_count") or 0)
    published = _parse_iso(item.get("published_at"))
    age_seconds = None
    if published is not None:
        try:
            age_seconds = max(60.0, now_ts - published.timestamp())
        except (OverflowError, OSError, ValueError):
            age_seconds = None
    age_hours = (age_seconds / 3600.0) if age_seconds is not None else None
    if age_hours:
        views_per_hour = views / max(1.0, age_hours)
    else:
        views_per_hour = None
    subs = (channel or {}).get("subscriber_count")
    views_per_sub = None
    if views_per_hour is not None:
        # A video with no publishing date cannot be judged as "rising": use a slow default.
        pass
    relative = None
    if subs is not None and subs > 0:
        relative = views / subs
    # Score uses log scales so one viral outlier does not flatten the whole board.
    velocity_for_score = views_per_hour if views_per_hour is not None else max(1.0, views / 2160.0)
    # Very high view-to-subscriber ratios are suspicious/outlier; cap for scoring but keep real value for display.
    ratio_cap = 10.0
    ratio_suspicious = bool(relative is not None and relative >= ratio_cap)
    relative_for_score = relative if relative is not None else max(1.0, views / 100_000.0)
    if ratio_suspicious:
        relative_for_score = ratio_cap
    velocity_score = math.log10(velocity_for_score + 1.0)
    relative_score = math.log10(relative_for_score + 1.0)
    age_days = (age_seconds / 86400.0) if age_seconds is not None else 365.0
    freshness = 1.0 / (1.0 + age_days / 120.0)       # strong penalty once a video is months old
    rise_score = round((0.6 * velocity_score + 0.4 * relative_score) * freshness, 2)
    if ratio_suspicious:
        item["ratio_suspicious"] = True
        item["ratio_warning"] = f"Very high view-to-subscriber ratio ({compact_number(relative)}×); treated as an outlier for ranking."

    item["age_seconds"] = int(age_seconds) if age_seconds is not None else None
    item["age_label"] = _age_label(age_seconds)
    item["views_per_hour"] = round(views_per_hour, 1) if views_per_hour is not None else None
    item["views_per_hour_label"] = (f"{compact_number(views_per_hour)} views/hr"
                                    if views_per_hour is not None else "views/hr unknown")
    item["channel_subs"] = subs
    item["channel_subs_label"] = (f"{compact_number(subs)} subscribers" if subs is not None
                                  else ("subscribers hidden" if channel else "channel size unknown"))
    item["views_per_sub"] = round(relative, 1) if relative is not None else None
    item["views_per_sub_label"] = (f"{compact_number(relative)}× channel subs" if relative is not None
                                   else "channel size unavailable")
    item["rise_score"] = rise_score
    item["rise_label"] = f"Rising score {rise_score:.2f}"
    return item


def enrich_item(item, channel=None, now=None):
    rising_metrics(item, channel, now)
    if item.get("ratio_suspicious") and item.get("risk") != "High risk":
        reason = item.get("ratio_warning") or "Very high view-to-subscriber ratio."
        prev = (item.get("risk_reason") or "").strip()
        item["risk"] = "Check carefully"
        item["risk_reason"] = (prev + "; " + reason) if prev else reason
    item["hooks"] = generate_hooks(item.get("title"), item.get("channel"))
    return item


# ------------------------------------------------------------------ hook generator
def _subject(title, limit=52):
    text = _clean(title, 180)
    text = re.sub(r"#\w+", "", text)
    text = re.sub(r"\s+", " ", text).strip(" \t-—–:;,.!?\"'“”‘’")
    if len(text) > limit:
        cut = text[:limit]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" -—–:;,.!?") + "…"
    return text or "this clip"


def _hook_quote(text, limit=7):
    words = _clean(text, 240).replace('"', '').replace("'", "").split()
    if not words:
        return ""
    return " ".join(words[:limit]).strip(" -??:;,.!?" )


def generate_hooks(title="", channel="", transcript="", frame_note=""):
    """Three opening lines grounded in transcript/frames. Never uses the raw title.
    Returns [] when there isn't enough information."""
    quote = _hook_quote(transcript, 8)
    frame = _hook_quote(frame_note, 8)
    # Need real evidence (transcript or frame note); do not invent from title.
    if not quote and not frame:
        return []
    subject = quote or frame
    hooks = [
        {"style": "question", "label": "Question", "seconds": 2,
         "text": f'What is really going on when "{subject}"?',
         "tip": "Put it on screen as text and say it in the first two seconds."},
        {"style": "claim", "label": "Bold claim", "seconds": 2,
         "text": f'"{subject}" matters more than it first seems.',
         "tip": "Deliver it flat and confident ? no long intro before it."},
        {"style": "watch", "label": "Watch the end", "seconds": 2,
         "text": f'Watch how "{subject}" plays out in this moment.',
         "tip": "Cut straight into the action after this line to keep the promise."},
    ]
    # If we have both, make the watch hook reference the visual.
    if frame and quote and frame.lower() != quote.lower():
        hooks[2]["text"] = f'Watch how "{quote}" lines up with what you see.'
    return hooks


def _script_hooks(item):
    hooks = item.get("hooks") if isinstance(item.get("hooks"), list) else None
    if hooks and len(hooks) == 3 and all(isinstance(h, dict) and h.get("text") for h in hooks):
        return hooks
    transcript = _clean(item.get("transcript") or item.get("transcript_excerpt") or "", 400)
    frame_note = _clean(item.get("frame_note") or item.get("visual_summary") or "", 240)
    return generate_hooks(transcript=transcript, frame_note=frame_note, channel=item.get("channel") or "")


def suggested_script(item):
    """A 30-second commentary skeleton for one clip (the user rewrites it in their own words)."""
    item = item or {}
    subject = _subject(item.get("title"), 70)
    channel = _clean(item.get("channel"), 60) or "the original creator"
    hooks = _script_hooks(item)
    hook_text = hooks[2]["text"] if len(hooks) > 2 else "Start with the most specific thing you noticed."
    sections = [
        {"at_seconds": 0, "seconds": 2, "label": "Hook (0?2s)",
         "text": hook_text,
         "tip": "Start mid-energy. Show the strongest frame while you say this."},
        {"at_seconds": 2, "seconds": 6, "label": "Set it up (2–8s)",
         "text": f"Here is what is actually happening in \"{subject}\" — and why it matters.",
         "tip": "Explain the moment in one sentence, as if telling a friend."},
        {"at_seconds": 8, "seconds": 12, "label": "Your take (8–20s)",
         "text": f"What did {channel} get right, what is missing, and what would you have done differently? Add one fact or opinion that is yours.",
         "tip": "This is the part that makes the clip yours — do not just describe the picture."},
        {"at_seconds": 20, "seconds": 6, "label": "Payoff (20–26s)",
         "text": "Pay off the promise from your hook, then land one clear conclusion.",
         "tip": "If you said \"watch what happens at the end\", deliver it now."},
        {"at_seconds": 26, "seconds": 4, "label": "Call to action (26–30s)",
         "text": "Follow for more breakdowns like this, and tell me in the comments what you noticed.",
         "tip": "Ask for one specific comment — it gives you ideas for the next episode."},
    ]
    full_text = "\n".join(f"[{s['label']}] {s['text']}" for s in sections)
    return {"ok": True, "title": _clean(item.get("title"), 180), "channel": channel,
            "hooks": hooks, "sections": sections, "full_text": full_text,
            "target_seconds": 30,
            "note": "Suggested skeleton only — rewrite it in your own words so the commentary is genuinely yours."}


# ------------------------------------------------------------------ series builder
_SERIES_FILE = "views.json"
_STORE_LOCK = threading.RLock()
SERIES_FORMATS = [
    "{series} — {topic} (Part {part})",
    "Why {topic} Went Wrong, Part {part}",
    "{topic}: What Actually Happened (Part {part})",
    "{series}: {topic} — Part {part}",
]
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
_ALLOWED_PLACEHOLDERS = {"series", "topic", "part"}


def _store_path() -> Path:
    config.VIEWS_DIR.mkdir(exist_ok=True)
    return config.VIEWS_DIR / _SERIES_FILE


def _read_store() -> dict:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    series = data.get("series") if isinstance(data.get("series"), list) else []
    clean = []
    for s in series:
        if (isinstance(s, dict) and isinstance(s.get("id"), str)
                and re.match(r"^[0-9a-f]{10}$", s["id"]) and s.get("name") and s.get("format")):
            clean.append(s)
    mon = data.get("monetisation") if isinstance(data.get("monetisation"), dict) else {}
    goal_date = str(mon.get("goal_date") or "")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", goal_date):
        goal_date = ""
    return {"series": clean[:20], "monetisation": {"goal_date": goal_date}}


def _write_store(store: dict):
    path = _store_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, indent=1), encoding="utf-8")
    tmp.replace(path)


def _validate_format(fmt: str) -> str:
    fmt = _clean(fmt, 120)
    if not fmt:
        raise ValueError("Enter the repeatable title format for the series.")
    found = _PLACEHOLDER_RE.findall(fmt)
    unknown = [name for name in found if name not in _ALLOWED_PLACEHOLDERS]
    if unknown:
        raise ValueError("The title format can only use {series}, {topic} and {part}.")
    if "part" not in found:
        raise ValueError("The title format must include {part} so each episode is numbered.")
    return fmt


def _clean_series_fields(data, existing=None):
    data = data or {}
    existing = existing or {}
    name = _clean(data.get("name", existing.get("name")), 60)
    if not name:
        raise ValueError("Give the series a name.")
    niche = _clean(data.get("niche", existing.get("niche")), 80)
    fmt = _validate_format(data.get("format", existing.get("format")) or SERIES_FORMATS[0])
    try:
        next_part = int(data.get("next_part", existing.get("next_part", 1)))
    except (TypeError, ValueError):
        raise ValueError("Next part number must be a whole number.")
    if not 1 <= next_part <= 9999:
        raise ValueError("Next part number must be between 1 and 9999.")
    return {"name": name, "niche": niche, "format": fmt, "next_part": next_part}


def list_series():
    with _STORE_LOCK:
        store = _read_store()
    return {"ok": True, "series": store["series"], "presets": SERIES_FORMATS}


def save_series(data):
    data = data if isinstance(data, dict) else {}
    with _STORE_LOCK:
        store = _read_store()
        sid = _clean(data.get("id"), 16)
        existing = next((s for s in store["series"] if s["id"] == sid), None)
        fields = _clean_series_fields(data, existing)
        now = time.time()
        if existing:
            existing.update(fields)
            existing["updated_at"] = now
            saved = existing
        else:
            if len(store["series"]) >= 20:
                raise ValueError("You already have 20 series. Delete one before adding another.")
            saved = {"id": uuid.uuid4().hex[:10], **fields, "created_at": now, "updated_at": now}
            store["series"].append(saved)
        _write_store(store)
    return {"ok": True, "series": saved, "list": store["series"], "presets": SERIES_FORMATS}


def delete_series(sid):
    with _STORE_LOCK:
        store = _read_store()
        before = len(store["series"])
        store["series"] = [s for s in store["series"] if s["id"] != sid]
        if len(store["series"]) == before:
            raise ValueError("That series was not found.")
        _write_store(store)
    return {"ok": True, "list": store["series"]}


def _hashtags_for(series, topic):
    tags, seen = [], set()
    for text in (topic, series.get("niche"), series.get("name")):
        for word in _TAG_WORD.findall(text or ""):
            key = word.lower()
            if key in _STOPWORDS or key in seen:
                continue
            seen.add(key)
            tags.append("#" + word[:1].upper() + word[1:].lower())
            if len(tags) >= 4:
                break
        if len(tags) >= 4:
            break
    for fixed in ("#Shorts",):
        if fixed.lower() not in seen:
            tags.append(fixed)
            seen.add(fixed.lower())
    return tags


def build_episode(sid, data):
    """Use the series' format for the next numbered episode and advance the counter."""
    data = data if isinstance(data, dict) else {}
    with _STORE_LOCK:
        store = _read_store()
        series = next((s for s in store["series"] if s["id"] == sid), None)
        if series is None:
            raise ValueError("Save the series first, then build the next episode.")
        topic = _clean(data.get("topic"), 70)
        if not topic:
            raise ValueError("Enter the episode topic (for example the subject of the clip).")
        part = int(series.get("next_part") or 1)
        title = (series["format"].replace("{series}", series["name"])
                 .replace("{topic}", topic).replace("{part}", str(part)))
        title = re.sub(r"\s+", " ", title).strip()[:100]
        hooks = []  # no transcript/frames available; do not invent hooks from the raw title/topic
        hook = "" 
        attr = data.get("attribution") if isinstance(data.get("attribution"), dict) else None
        creator = _clean((attr or {}).get("creator") or data.get("creator"), 100)
        if creator:
            cleaned_attr = {
                "creator": creator,
                "title": _clean((attr or {}).get("title") or topic, 150),
                "source_url": _clean((attr or {}).get("source_url") or data.get("source_url"), 300),
                "license": "creativeCommon" if (attr or {}).get("license") == "creativeCommon" or data.get("license") == "creativeCommon" else "",
            }
            description = build_description(cleaned_attr, hook=hook)
            credit_line = f"Part {part} of {series['name']}" + (f" - a series about {series['niche']}." if series.get("niche") else ".")
            description = description.rstrip() + "\n\n" + credit_line + "\n"
        else:
            description = (f"{title}\n\n"
                           f"Part {part} of {series['name']} — a repeatable series"
                           + (f" about {series['niche']}." if series.get("niche") else ".") + "\n"
                           "Credit the original creator and add the disclaimer before publishing.\n")
        tags = _hashtags_for(series, topic)
        description = (description + " ".join(tags))[:4900]
        caption = (f"{title}\n{hook}\nPart {part} of {series['name']}.\n" + " ".join(tags))[:400]
        video_id = _clean(data.get("video_id"), 16)
        if not re.match(r"^[A-Za-z0-9_-]{11}$", video_id):
            video_id = ""
        episode = {"series_id": series["id"], "series_name": series["name"], "niche": series.get("niche") or "",
                   "part": part, "topic": topic, "title": title, "hook": hook,
                   "description": description, "caption": caption, "hashtags": tags,
                   "video_id": video_id, "creator": creator,
                   "source_url": _clean((attr or {}).get("source_url") or data.get("source_url"), 300),
                   "license": "creativeCommon" if ((attr or {}).get("license") == "creativeCommon" or data.get("license") == "creativeCommon") else ""}
        series["next_part"] = part + 1
        series["updated_at"] = time.time()
        series["last_episode"] = {"part": part, "topic": topic, "title": title, "at": series["updated_at"]}
        _write_store(store)
    return {"ok": True, "episode": episode, "series": series, "list": store["series"]}


# ------------------------------------------------------------------ originality meter
ORIGINALITY_THRESHOLD = 50


def _norm_text(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def score_originality(upload_id, data, upload_meta=None, commentary_info=None):
    """Score how much of the clip is the user's own work (out of 100, pass mark 50).

    Pillars (25 each): voice, edits, text, comparison. The recording and licence
    checks use server-side data; the remaining answers come from the publish form.
    """
    data = data if isinstance(data, dict) else {}
    upload_meta = upload_meta if isinstance(upload_meta, dict) else {}
    extras = data.get("extras") if isinstance(data.get("extras"), dict) else {}
    if commentary_info is None:
        commentary_info = commentary.active_for(upload_id, upload_meta)

    # 1) Voice / face: a real recording saved by the Commentary studio.
    # Server-generated AI voiceovers (auto_create TTS) are never the user's own voice.
    if commentary_info and not commentary_info.get("generated"):
        kind = commentary_info.get("kind") or "voice"
        voice_pts = 25
        voice_detail = (f"Facecam reaction saved ({commentary_info.get('filename')})" if kind == "face"
                        else f"Voiceover saved ({commentary_info.get('filename')})")
    elif commentary_info:
        voice_pts, voice_detail = 0, "AI/generated voiceover is not counted as your own voice. Record your own instead."
    else:
        voice_pts, voice_detail = 0, "No commentary recording found for this source."

    # 2) Edits: manual camera work recorded with the render, or declared extra edits.
    cam = data.get("camera") if isinstance(data.get("camera"), dict) else {}
    mode = cam.get("mode") if cam.get("mode") in ("track", "fixed", "stack", "manual") else "track"
    try:
        zoom = float(cam.get("zoom") or 1.0)
    except (TypeError, ValueError):
        zoom = 1.0
    keyframes = cam.get("keyframes") if isinstance(cam.get("keyframes"), list) else []
    cam_pts, cam_detail = 0, "Automatic crop only."
    if mode == "manual" and len([k for k in keyframes if isinstance(k, dict)]) >= 2:
        cam_pts, cam_detail = 25, "Manual camera path with multiple keyframes."
    elif mode == "manual" and len([k for k in keyframes if isinstance(k, dict)]) == 1:
        cam_pts, cam_detail = 15, "Manual camera keyframe."
    elif zoom > 1.05 or mode in ("fixed", "stack"):
        cam_pts, cam_detail = 12, f"Custom framing ({mode}, {zoom:.2f}× zoom)."
    if extras.get("own_edits"):
        edits_pts, edits_detail = 25, "You confirmed extra edits outside the automatic cut."
    else:
        edits_pts, edits_detail = cam_pts, cam_detail

    # 3) Text: custom title, rewritten description, on-screen text or a series episode.
    text_pts, text_bits = 0, []
    title, default_title = _clean(data.get("title"), 100), _clean(data.get("default_title"), 100)
    if title and default_title and _norm_text(title) != _norm_text(default_title):
        text_pts += 10
        text_bits.append("custom YouTube title")
    desc, auto_desc = str(data.get("description") or ""), str(data.get("auto_description") or "")
    if desc.strip() and auto_desc.strip() and _norm_text(desc) != _norm_text(auto_desc):
        text_pts += 10
        text_bits.append("rewritten description")
    if extras.get("own_text"):
        text_pts += 10
        text_bits.append("on-screen text / script")
    if extras.get("rewritten_script"):
        text_pts = max(text_pts, 25)
        text_bits.append("rewritten commentary script")
    series_used = bool(_clean(data.get("series_id"), 16)) or bool(extras.get("series"))
    if series_used:
        text_pts += 10
        text_bits.append("series framing")
    text_pts = min(25, text_pts)
    text_detail = ("Your text: " + ", ".join(text_bits) + ".") if text_bits else "Only the automatic credit and caption text."

    # 4) Comparison / added context.
    cmp_checked = bool(extras.get("comparison"))
    note = _clean(extras.get("comparison_note"), 400)
    if cmp_checked and len(note) >= 10:
        comparison_pts, comparison_detail = 25, f"Comparison/context: {note[:90]}{'…' if len(note) > 90 else ''}"
    elif cmp_checked:
        comparison_pts, comparison_detail = 0, "Describe the comparison or extra context (at least 10 characters)."
    else:
        comparison_pts, comparison_detail = 0, "No comparison or added context declared."

    total = voice_pts + edits_pts + text_pts + comparison_pts
    required = upload_meta.get("license") == "creativeCommon"
    passed = total >= ORIGINALITY_THRESHOLD
    if passed:
        status = "Original enough to publish"
        message = f"Originality score {total}/100 — passes the {ORIGINALITY_THRESHOLD}-point mark."
    else:
        status = "Blocked: too close to a repost"
        message = (f"Originality score {total}/100 — a Creative Commons clip needs at least "
                   f"{ORIGINALITY_THRESHOLD}. Record commentary, add your own edits/text, or add a comparison.")
    return {
        "ok": True, "score": total, "max": 100, "threshold": ORIGINALITY_THRESHOLD,
        "pass": passed, "required": required, "status": status, "message": message,
        "commentary": commentary_info or None,
        "voice_recording": ({"kind": commentary_info.get("kind"), "filename": commentary_info.get("filename"),
                             "key": commentary_info.get("key")} if commentary_info else None),
        "pillars": [
            {"key": "voice", "label": "Your voice / face", "points": voice_pts, "max": 25, "detail": voice_detail},
            {"key": "edits", "label": "Edits", "points": edits_pts, "max": 25, "detail": edits_detail},
            {"key": "text", "label": "Text", "points": text_pts, "max": 25, "detail": text_detail},
            {"key": "comparison", "label": "Comparison / added context", "points": comparison_pts, "max": 25, "detail": comparison_detail},
        ],
        "summary": [f"{p['label']}: {p['points']}/25" for p in [
            {"label": "Voice", "points": voice_pts}, {"label": "Edits", "points": edits_pts},
            {"label": "Text", "points": text_pts}, {"label": "Comparison", "points": comparison_pts}]],
    }


# ------------------------------------------------------------------ monetisation tracker
MON_TTL_SECONDS = 300
# YouTube Partner Program thresholds. The standard bar is 1,000 subscribers plus
# either 4,000 public watch hours (365 days) or 10M Shorts views (90 days).
# For new applicants from 2027-02-01 the ad-revenue bar rises to 8,000 watch hours
# or 20M Shorts views (fan funding already unlocks at the 500-subscriber tier).
MON_GOALS_STANDARD = {"subscribers": 1000, "watch_hours": 4000, "shorts_views": 10_000_000}
MON_GOALS_NEW_APPLICANT = {"subscribers": 1000, "watch_hours": 8000, "shorts_views": 20_000_000}
NEW_APPLICANT_FROM = _dt.date(2027, 2, 1)
# Nearer subscriber milestones shown before the 1,000-subscriber goal so progress
# feels reachable (16 subs, 8.8K views is a long way from 1,000).
MON_MILESTONES = [
    (100, "100 subscribers", "nearer goal"),
    (500, "500-subscriber early tier — fan funding, not ad money yet", "early tier"),
]
_MON_CACHE = {}
_MON_LOCK = threading.Lock()
ANALYTICS_SCOPE = getattr(youtube_auth, "ANALYTICS_SCOPE", "https://www.googleapis.com/auth/yt-analytics.readonly")


def _today():
    return _dt.datetime.now(_dt.timezone.utc).date()


def _day_str(days_ago, today=None):
    today = today or _today()
    return (today - _dt.timedelta(days=days_ago)).isoformat()


def _goal_date_info(goal_date):
    info = {"goal_date": goal_date or "", "days_left": None, "days_note": ""}
    if not goal_date:
        return info
    try:
        target = _dt.date.fromisoformat(goal_date)
    except ValueError:
        return info
    delta = (target - _today()).days
    info["days_left"] = max(0, delta)
    info["days_note"] = ("Goal date has passed" if delta < 0 else
                         ("Goal date is today" if delta == 0 else f"{delta} day{'s' if delta != 1 else ''} left"))
    return info


def _video_format(duration_seconds):
    return "Shorts" if duration_seconds is not None and duration_seconds <= 60 else "Long-form"


def _parse_duration(value):
    match = re.match(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$", str(value or ""))
    if not match:
        return None
    days, hours, minutes, seconds = match.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)


def _channel_and_uploads():
    """Read the connected channel and its 50 newest uploads (3 Data API units)."""
    data = youtube_auth.api_get("channels", {"part": "snippet,statistics,contentDetails", "mine": "true"})
    items = data.get("items") or []
    if not items:
        raise youtube_auth.YouTubeError("No YouTube channel was found for this account.")
    ch = items[0]
    snippet, stats, details = ch.get("snippet") or {}, ch.get("statistics") or {}, ch.get("contentDetails") or {}
    thumbs = snippet.get("thumbnails") or {}
    channel = {
        "id": ch.get("id") or "",
        "title": _clean(snippet.get("title"), 100) or "Your channel",
        "thumbnail": (thumbs.get("default") or {}).get("url") or "",
        "subscribers": _safe_int(stats.get("subscriberCount")),
        "subscribers_hidden": stats.get("subscriberCount") is None,
        "views": _safe_int(stats.get("viewCount")) or 0,
        "video_count": _safe_int(stats.get("videoCount")) or 0,
    }
    uploads = (details.get("relatedPlaylists") or {}).get("uploads") or ""
    video_ids = []
    if uploads and re.match(r"^[A-Za-z0-9_-]{10,64}$", uploads):
        played = youtube_auth.api_get("playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": 50})
        for entry in played.get("items") or []:
            vid = ((entry or {}).get("contentDetails") or {}).get("videoId")
            if vid and re.match(r"^[A-Za-z0-9_-]{11}$", vid) and vid not in video_ids:
                video_ids.append(vid)
    videos = []
    if video_ids:
        detail = youtube_auth.api_get("videos", {"part": "snippet,statistics,contentDetails",
                                                 "id": ",".join(video_ids[:50])})
        for item in detail.get("items") or []:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "")
            snip, st, cd = item.get("snippet") or {}, item.get("statistics") or {}, item.get("contentDetails") or {}
            videos.append({
                "id": vid,
                "title": _clean(snip.get("title"), 180),
                "published_at": _clean(snip.get("publishedAt"), 40),
                "view_count": _safe_int(st.get("viewCount")) or 0,
                "duration_seconds": _parse_duration(cd.get("duration")),
            })
    return channel, videos


def _analytics_video_rows(days, max_results=100):
    """YouTube Analytics report per video: views, estimated minutes, subscribers gained."""
    end = _today()
    start = end - _dt.timedelta(days=days)
    params = {
        "ids": "channel==MINE",
        "startDate": start.isoformat(), "endDate": end.isoformat(),
        "metrics": "views,estimatedMinutesWatched,subscribersGained",
        "dimensions": "video", "sort": "-subscribersGained", "maxResults": str(max_results),
    }
    data = youtube_auth.analytics_get(params)
    headers = [h.get("name") for h in (data.get("columnHeaders") or []) if isinstance(h, dict)]
    rows = []
    for raw in data.get("rows") or []:
        if not isinstance(raw, (list, tuple)):
            continue
        rec = dict(zip(headers, raw))
        vid = str(rec.get("video") or "")
        if not vid:
            continue
        rows.append({
            "video_id": vid,
            "views": float(rec.get("views") or 0),
            "minutes": float(rec.get("estimatedMinutesWatched") or 0),
            "subscribers_gained": float(rec.get("subscribersGained") or 0),
        })
    return rows


def _fetch_monetisation_data():
    """Gather raw channel data + analytics (or honest fallbacks when analytics is missing)."""
    st = youtube_auth.status()
    if not st.get("connected"):
        return {"ready": False,
                "message": "Connect your YouTube channel in Settings → YouTube to track subscribers, views and formats."}
    scopes = st.get("scopes") or []
    has_analytics = ANALYTICS_SCOPE in scopes
    try:
        channel, videos = _channel_and_uploads()
    except youtube_auth.YouTubeError as exc:
        return {"ready": False, "message": str(exc)}
    except Exception as exc:                          # never turn a tracker page into a 500
        return {"ready": False, "message": f"Could not read your channel data right now: {str(exc)[:160]}"}
    by_id = {v["id"]: v for v in videos}
    today = _today()
    analytics_rows = None
    analytics_error = ""
    if has_analytics:
        try:
            analytics_rows = _analytics_video_rows(365, 100)
        except Exception as exc:                      # quota / API failure degrades gracefully
            analytics_error = str(exc)
            analytics_rows = None
    analytics_ok = analytics_rows is not None

    # Durations for videos that appear in analytics but are not in the newest 50 uploads.
    if analytics_rows:
        missing = [r["video_id"] for r in analytics_rows if r["video_id"] not in by_id]
        for i in range(0, min(len(missing), 200), 50):
            chunk = missing[i:i + 50]
            if not all(re.match(r"^[A-Za-z0-9_-]{11}$", vid) for vid in chunk):
                continue
            try:
                detail = youtube_auth.api_get("videos", {"part": "snippet,statistics,contentDetails",
                                                         "id": ",".join(chunk)})
                for item in detail.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    vid = str(item.get("id") or "")
                    cd, snip = item.get("contentDetails") or {}, item.get("snippet") or {}
                    by_id[vid] = {"id": vid, "title": _clean(snip.get("title"), 180),
                                  "published_at": _clean(snip.get("publishedAt"), 40),
                                  "duration_seconds": _parse_duration(cd.get("duration"))}
            except Exception:
                pass

    subs = channel.get("subscribers")
    # The ad-revenue bar switches to the new-applicant thresholds on NEW_APPLICANT_FROM.
    new_bar = today >= NEW_APPLICANT_FROM
    active_goals = MON_GOALS_NEW_APPLICANT if new_bar else MON_GOALS_STANDARD
    subs_goal = active_goals["subscribers"]
    goals = []
    # Nearer subscriber milestones first, so a small channel sees reachable next steps
    # before the 1,000-subscriber Partner threshold.
    for milestone, milestone_label, milestone_tag in MON_MILESTONES:
        goals.append({
            "key": f"subs_{milestone}", "label": milestone_label, "current": subs,
            "target": milestone,
            "needed": (max(0, milestone - subs) if subs is not None else None),
            "met": (subs is not None and subs >= milestone), "available": subs is not None,
            "milestone": True, "tag": milestone_tag,
            "note": ("Subscriber count is hidden by YouTube." if subs is None
                     else ("Reached ✓" if subs >= milestone else f"{max(0, milestone - subs)} more subscribers")),
        })
    goals.append({
        "key": "subscribers", "label": "Subscribers (Partner threshold)", "current": subs, "target": subs_goal,
        "needed": (max(0, subs_goal - subs) if subs is not None else None),
        "met": (subs is not None and subs >= subs_goal), "available": subs is not None,
        "note": ("Subscriber count is hidden by YouTube." if subs is None else ""),
    })

    # Shorts views in the last 90 days: analytics rows filtered by duration <= 60s.
    cutoff = today - _dt.timedelta(days=90)
    if analytics_ok:
        # The 365-day report is enough for watch hours. For Shorts we need windowed
        # views; use the last 90 days from recent uploads when available, otherwise
        # an honest estimate from their lifetime view counts.
        shorts_views = 0
        for v in videos:
            published = _parse_iso(v.get("published_at"))
            if (v.get("duration_seconds") is not None and v["duration_seconds"] <= 60
                    and published is not None and published.date() >= cutoff):
                shorts_views += int(v.get("view_count") or 0)
        shorts_estimate = True
        shorts_note = "Rough estimate from lifetime views of your Shorts uploaded in the last 90 days; YouTube counts only engaged views from public Shorts towards eligibility."
        if analytics_rows is not None:
            # Analytics rows cover the last 365 days, so this remains an estimate
            # unless a 90-day report was requested below.
            pass
        try:
            recent90 = _analytics_video_rows(90, 100)
            detailed = 0
            for row in recent90:
                info = by_id.get(row["video_id"]) or {}
                dur = info.get("duration_seconds")
                if dur is not None and dur <= 60:
                    detailed += int(row["views"])
            if recent90:
                shorts_views = detailed
                shorts_estimate = False
                shorts_note = "From YouTube Analytics (last 90 days, videos up to 60 seconds)."
        except Exception:
            pass
    else:
        shorts_views = 0
        for v in videos:
            published = _parse_iso(v.get("published_at"))
            if (v.get("duration_seconds") is not None and v["duration_seconds"] <= 60
                    and published is not None and published.date() >= cutoff):
                shorts_views += int(v.get("view_count") or 0)
        shorts_estimate = True
        shorts_note = "Rough estimate from lifetime views of Shorts uploaded in the last 90 days; exact Shorts views need YouTube Analytics."
    shorts_target = active_goals["shorts_views"]
    goals.append({
        "key": "shorts_views", "label": "Shorts views (last 90 days)", "current": int(shorts_views),
        "target": shorts_target, "needed": max(0, shorts_target - int(shorts_views)),
        "met": int(shorts_views) >= shorts_target, "available": True, "estimate": True if not analytics_ok or locals().get("shorts_estimate", True) else False,
        "note": shorts_note,
    })

    if analytics_ok:
        watch_minutes = sum(r["minutes"] for r in analytics_rows or [])
        watch_hours = round(watch_minutes / 60.0, 1)
        watch_target = active_goals["watch_hours"]
        goals.append({
            "key": "watch_hours", "label": "Public watch hours (last 365 days)", "current": watch_hours,
            "target": watch_target, "needed": max(0, round(watch_target - watch_hours, 1)),
            "met": watch_hours >= watch_target, "available": True, "estimate": False,
            "note": "From YouTube Analytics (last 365 days).",
        })
    else:
        goals.append({
            "key": "watch_hours", "label": "Public watch hours (last 365 days)", "current": None,
            "target": active_goals["watch_hours"], "needed": None, "met": False, "available": False,
            "estimate": False,
            "note": ("Reconnect YouTube with analytics access to track watch hours."
                     if not has_analytics else f"Analytics could not be read: {analytics_error[:160]}"),
        })

    # Formats: subscribers gained by format when analytics is available, else views by format.
    if analytics_ok:
        buckets = {}
        for row in analytics_rows or []:
            info = by_id.get(row["video_id"]) or {}
            fmt = _video_format(info.get("duration_seconds"))
            bucket = buckets.setdefault(fmt, {"format": fmt, "videos": 0, "views": 0.0,
                                              "subscribers_gained": 0.0, "watch_hours": 0.0})
            bucket["videos"] += 1
            bucket["views"] += row["views"]
            bucket["subscribers_gained"] += row["subscribers_gained"]
            bucket["watch_hours"] += row["minutes"] / 60.0
        formats = sorted(buckets.values(), key=lambda b: b["subscribers_gained"], reverse=True)
        total_subs_gained = sum(b["subscribers_gained"] for b in formats)
        for b in formats:
            b["views"] = int(round(b["views"]))
            b["subscribers_gained"] = int(round(b["subscribers_gained"]))
            b["watch_hours"] = round(b["watch_hours"], 1)
            b["share"] = round((b["subscribers_gained"] / total_subs_gained * 100), 1) if total_subs_gained > 0 else 0.0
        formats_metric = "subscribers"
        formats_note = "Subscribers gained per format, from YouTube Analytics (last 365 days)."
        formats_title = "Which formats bring in the most subscribers"
    else:
        buckets = {}
        for v in videos:
            published = _parse_iso(v.get("published_at"))
            if published is None or published.date() < today - _dt.timedelta(days=365):
                continue
            fmt = _video_format(v.get("duration_seconds"))
            bucket = buckets.setdefault(fmt, {"format": fmt, "videos": 0, "views": 0})
            bucket["videos"] += 1
            bucket["views"] += int(v.get("view_count") or 0)
        formats = sorted(buckets.values(), key=lambda b: b["views"], reverse=True)
        total_views = sum(b["views"] for b in formats)
        for b in formats:
            b["subscribers_gained"] = None
            b["share"] = round((b["views"] / total_views * 100), 1) if total_views > 0 else 0.0
        formats_metric = "views"
        formats_note = ("Subscriber-by-format needs YouTube Analytics access. Showing views by format instead — "
                        "reconnect YouTube in Settings and accept analytics permission to see subscribers gained.")
        formats_title = "Formats by views (subscriber data needs YouTube Analytics)"

    # Eligibility: 1,000 subscribers + (4,000 public watch hours / 12 months OR 10M Shorts views / 90 days),
    # or the new-applicant bar (8,000 watch hours OR 20M Shorts views) once its date passes.
    subs_met = subs is not None and subs >= subs_goal
    shorts_met = shorts_views >= shorts_target
    watch_goal = next(g for g in goals if g["key"] == "watch_hours")
    watch_met = bool(watch_goal["available"] and watch_goal["met"])
    content_met = bool(shorts_met or watch_met)
    missing = []
    if not subs_met:
        missing.append("subscribers")
    if analytics_ok:
        if not watch_met and not shorts_met:
            missing.append("watch hours or Shorts views")
    else:
        if not shorts_met:
            missing.append("watch hours or Shorts views")
    if not analytics_ok and subs_met and shorts_met:
        eligible = True
    elif not subs_met:
        eligible = False
    elif analytics_ok:
        eligible = bool(watch_met or shorts_met)
    else:
        eligible = None         # cannot confirm watch hours without analytics
    if eligible:
        eligibility_note = "You meet the YouTube Partner Program thresholds shown here (YouTube makes the final decision)."
    elif eligible is False:
        # Plain-language summary, e.g. "984 more subscribers, plus either the Shorts views or the watch hours."
        bits = []
        if not subs_met:
            if subs is not None:
                bits.append(f"{max(0, subs_goal - subs):,} more subscribers")
            else:
                bits.append("more subscribers (your subscriber count is hidden)")
        if not content_met:
            bits.append("either the Shorts views or the watch hours")
        if len(bits) >= 2:
            eligibility_note = f"{bits[0]}, plus {bits[1]}."
        elif bits:
            first = bits[0][0].upper() + bits[0][1:]
            eligibility_note = first + "."
        else:
            eligibility_note = "Keep growing — review the goals below."
    else:
        eligibility_note = ("You meet the subscriber and estimated Shorts targets, but reconnect YouTube with analytics "
                            "access to confirm public watch hours.")
    next_milestone = next(({"target": g["target"], "needed": g["needed"], "label": g["label"], "tag": g.get("tag", "")}
                           for g in goals if g.get("milestone") and not g["met"]), None)
    bar_info = {
        "key": "new_applicant" if new_bar else "standard",
        "label": "New-applicant ad-revenue bar" if new_bar else "Current YouTube Partner bar",
        "subscribers": subs_goal, "watch_hours": active_goals["watch_hours"],
        "shorts_views": active_goals["shorts_views"], "switch_date": NEW_APPLICANT_FROM.isoformat(),
        "upcoming": not new_bar,
        "upcoming_watch_hours": MON_GOALS_NEW_APPLICANT["watch_hours"],
        "upcoming_shorts_views": MON_GOALS_NEW_APPLICANT["shorts_views"],
    }
    return {
        "ready": True, "analytics": analytics_ok, "analytics_scope": has_analytics,
        "analytics_error": analytics_error if has_analytics and not analytics_ok else "",
        "channel": channel, "goals": goals, "formats": formats, "formats_metric": formats_metric,
        "formats_title": formats_title, "formats_note": formats_note,
        "eligible": eligible, "eligibility_note": eligibility_note, "missing": missing,
        "next_milestone": next_milestone, "bar": bar_info,
        "source": "YouTube Analytics + YouTube Data API" if analytics_ok else "YouTube Data API",
    }


def monetisation(force=False, goal_date=None):
    """Cached monetisation snapshot with the user's goal date and days left."""
    with _STORE_LOCK:
        store = _read_store()
    saved_goal = store["monetisation"]["goal_date"]
    goal = _goal_date_info(saved_goal)
    cache_key = saved_goal
    now = time.time()
    data = None
    with _MON_LOCK:
        cached = _MON_CACHE.get(cache_key)
        if cached and not force and now - cached[0] < MON_TTL_SECONDS:
            data = json.loads(json.dumps(cached[1]))
    if data is None:
        data = _fetch_monetisation_data()
        data["fetched_at"] = now
        with _MON_LOCK:
            if len(_MON_CACHE) > 8:
                _MON_CACHE.clear()
            _MON_CACHE[cache_key] = (now, json.loads(json.dumps(data)))
    data.update(goal)
    data["goal_days_note"] = goal["days_note"]
    return data


def set_goal_date(value):
    text = _clean(value, 10)
    if text and not re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        raise ValueError("Choose a valid goal date.")
    if text:
        try:
            _dt.date.fromisoformat(text)
        except ValueError:
            raise ValueError("Choose a valid goal date.")
    with _STORE_LOCK:
        store = _read_store()
        store["monetisation"]["goal_date"] = text
        _write_store(store)
    with _MON_LOCK:
        _MON_CACHE.clear()
    return {"ok": True, **_goal_date_info(text)}


def clear_monetisation_cache():
    with _MON_LOCK:
        _MON_CACHE.clear()
