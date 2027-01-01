"""Video Clipper - Flask application (final version)."""
import io
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
import webbrowser
import zipfile
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, redirect, render_template, request, send_file,
                   url_for)

import config
from services import (ai_clips, auto_create, commentary, jobs, views_engine, youtube_auth, youtube_discover,
                      youtube_fetch, youtube_pipeline, youtube_upload)
from services.attribution import AttributionError, build_description, clean_attribution
from services.framing import plan_framing
from services.pipeline import load_analysis, rank, run_pipeline
from services.render_pipeline import render_stages, run_render
from services.system_check import print_report, run_system_check
from services.video_processor import (FFmpegMissingError, VideoInvalidError, _NO_WINDOW, _require_tools,
                                      check_ffmpeg, probe_video)
from services.youtube_metadata import YouTubeURLError, fetch_metadata, parse_youtube_url

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_BYTES
# Reject requests whose Host header is not this computer (blocks DNS rebinding).
app.config["TRUSTED_HOSTS"] = sorted({h for h in (config.HOST, "127.0.0.1", "localhost", "[::1]")
                                     if h and h not in ("0.0.0.0", "::")})
config.ensure_folders()

ID_RE = re.compile(r"^[0-9a-f]{32}$")
CLIP_FILE_RE = re.compile(r"^clip\d{1,3}_\d{1,6}-\d{1,6}_[0-9a-f]{6}\.mp4$")
RENDER_FORMATS = ("vertical", "landscape")
RENDER_MANIFEST_NAME = ".renders.json"
RENDER_MANIFEST_VERSION = 1
RENDER_PRUNE_GRACE_SECONDS = 600      # never delete a movie this fresh unless the manifest already owned it
_RENDER_MANIFEST_LOCK = threading.Lock()
SUB_STYLES = {"clean", "bold", "minimal"}
WHISPER_MODELS = {"tiny", "base", "small"}
# Empty means "detect automatically". These are the languages the settings menu offers.
LANGUAGES = {"en", "ur", "hi", "bn", "es", "fr", "de", "pt", "it", "nl", "ar", "fa",
             "tr", "ru", "uk", "pl", "id", "vi", "th", "ja", "ko", "zh"}


def cleanup_old_files():
    """Delete uploads/outputs/work files older than FILE_MAX_AGE_HOURS."""
    cutoff = time.time() - config.FILE_MAX_AGE_HOURS * 3600
    for folder in (config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR):
        for f in folder.iterdir():
            if f.name == ".gitkeep":
                continue
            try:
                if f.stat().st_mtime < cutoff:
                    shutil.rmtree(f) if f.is_dir() else f.unlink()
            except OSError:
                pass
    commentary.cleanup_old(cutoff)
    auto_create.cleanup_old(cutoff)


def read_upload_meta(upload_id: str) -> dict:
    """The small JSON record saved with a YouTube download (source video id, licence...)."""
    if not ID_RE.match(upload_id or ""):
        return {}
    try:
        data = json.loads((config.UPLOAD_DIR / f"{upload_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def find_upload(upload_id: str):
    """Safely find the stored video for an upload ID (never trusts user paths)."""
    if not ID_RE.match(upload_id or ""):
        return None
    for f in config.UPLOAD_DIR.glob(upload_id + ".*"):
        if f.suffix.lower() in config.ALLOWED_EXTENSIONS:
            return f
    return None


def save_upload_meta(upload_id: str, **fields):
    """Merge information into an upload's sidecar JSON (used to remember credit details)."""
    if not ID_RE.match(upload_id or ""):
        return
    path = config.UPLOAD_DIR / f"{upload_id}.json"
    info = {}
    if path.exists():
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
    info.setdefault("upload_id", upload_id)
    info.update({k: v for k, v in fields.items() if v is not None})
    try:
        path.write_text(json.dumps(info), encoding="utf-8")
    except OSError:
        pass


def analysis_summary(upload_id: str):
    """Small summary of the saved analysis, or None when the video has not been analysed."""
    folder = config.WORK_DIR / upload_id
    meta_file = folder / "analysis.json"
    if not meta_file.exists() or not (folder / "signals.npz").exists():
        return None
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    sentences = meta.get("sentences") or []
    return {"duration": meta.get("duration"),
            "language": meta.get("language") or "unknown",
            "words": sum(int(s.get("words") or 0) for s in sentences),
            "sentences": len(sentences)}


def _manifest_formats(raw) -> dict:
    """Keep only valid, unique clip filenames for each format."""
    cleaned = {}
    for fmt in RENDER_FORMATS:
        names = raw.get(fmt) if isinstance(raw, dict) else None
        kept = []
        for name in names if isinstance(names, list) else []:
            if isinstance(name, str) and CLIP_FILE_RE.match(name) and name not in kept:
                kept.append(name)
        cleaned[fmt] = kept
    return cleaned


def load_render_manifest(upload_id: str):
    """The saved per-format filename lists, or None when no valid manifest exists yet."""
    try:
        raw = json.loads((config.OUTPUT_DIR / upload_id / RENDER_MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(raw, dict) or raw.get("version") != RENDER_MANIFEST_VERSION
            or not isinstance(raw.get("formats"), dict)):
        return None
    return {"version": RENDER_MANIFEST_VERSION, "formats": _manifest_formats(raw["formats"])}


def _write_render_manifest(upload_id: str, formats: dict):
    folder = config.OUTPUT_DIR / upload_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / RENDER_MANIFEST_NAME
    tmp = folder / (RENDER_MANIFEST_NAME + ".tmp")
    tmp.write_text(json.dumps({"version": RENDER_MANIFEST_VERSION, "formats": formats}), encoding="utf-8")
    tmp.replace(path)                  # atomic: readers never see half a manifest


def _count_manifest_renders(upload_id: str, manifest) -> int:
    folder = config.OUTPUT_DIR / upload_id
    if manifest is None or not folder.is_dir():
        return 0
    names = {name for fmt in RENDER_FORMATS for name in manifest["formats"].get(fmt, [])}
    try:
        return sum(1 for name in names if (folder / name).is_file())
    except OSError:
        return 0


def rendered_count(upload_id: str) -> int:
    """How many current rendered clips this upload has.

    Uses the render manifest when it exists. Output folders created before the
    manifest existed fall back to counting their MP4 files until the browser
    sends the current clip sets once.
    """
    folder = config.OUTPUT_DIR / upload_id
    if not folder.is_dir():
        return 0
    with _RENDER_MANIFEST_LOCK:
        manifest = load_render_manifest(upload_id)
        if manifest is not None:
            return _count_manifest_renders(upload_id, manifest)
    try:
        return sum(1 for f in folder.iterdir() if f.suffix.lower() == ".mp4")
    except OSError:
        return 0


def upload_entry(upload_id: str, video: Path, info: dict) -> dict:
    """One row for the 'Recent videos on this computer' list."""
    try:
        stat = video.stat()
    except OSError:
        stat = None
    summary = analysis_summary(upload_id)
    return {
        "upload_id": upload_id,
        "original_name": info.get("original_name") or video.name,
        "size_bytes": info.get("size_bytes") or (stat.st_size if stat else 0),
        "uploaded_at": info.get("uploaded_at") or (stat.st_mtime if stat else 0),
        # Only real YouTube downloads carry a video ID. A local upload may also
        # have a credit link (source_url) pointing at YouTube, so don't use that.
        "source": info.get("source") or ("youtube" if info.get("source_video_id") else "upload"),
        "source_url": info.get("source_url") or "",
        "creator": info.get("creator") or "",
        "title": info.get("title") or "",
        "license": info.get("license") or "",
        "video": info.get("video") or {},
        "has_analysis": summary is not None,
        "analysis": summary,
        "rendered_clips": rendered_count(upload_id),
        "preview_url": f"/media/uploads/{upload_id}",
    }


def error(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def json_body() -> dict:
    """The request JSON body, but only when it is an object (never a list/scalar)."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def job_client_token(data) -> str | None:
    """Optional browser-made request token, used to find a job after a reload."""
    token = data.get("client_token") if isinstance(data, dict) else None
    return token if isinstance(token, str) and ID_RE.match(token) else None


@app.before_request
def require_json_for_api_writes():
    """Every state-changing API call must send JSON.

    A cross-site HTML form cannot send Content-Type: application/json, and a
    cross-site fetch that tries triggers a CORS preflight this app never allows.
    /api/upload and the commentary recording upload are the exceptions: both
    are multipart file uploads.
    """
    is_recording = ((request.path.startswith("/api/commentary/")
                     or (request.path.startswith("/api/auto/") and request.path.endswith("/voice/recording")))
                    and request.mimetype == "multipart/form-data")
    if (request.path.startswith("/api/") and request.path != "/api/upload" and not is_recording
            and request.method in ("POST", "PUT", "PATCH", "DELETE") and not request.is_json):
        return error("This action needs a JSON request (Content-Type: application/json).", 415)


def clean_settings(raw: dict, fmt: str) -> dict:
    """Validate the settings the browser sends; never trust them blindly."""
    raw = raw or {}
    try:
        count = int(raw.get("count", 5))
        mn, mx = int(raw.get("min", 30)), int(raw.get("max", 60))
    except (TypeError, ValueError):
        raise ValueError("Clip settings contain invalid numbers.")
    if not 1 <= count <= 30:
        raise ValueError("Number of clips must be between 1 and 30.")
    if not (5 <= mn <= 600 and 5 <= mx <= 600) or mn > mx:
        raise ValueError("Clip duration must be 5-600 seconds and minimum cannot exceed maximum.")
    quality = str(raw.get("quality") or "1080")
    if quality not in ("480", "720", "1080"):
        raise ValueError("Clip quality must be 480, 720 or 1080.")
    download_quality = str(raw.get("downloadQuality") or "480")
    if download_quality not in ("480", "720", "1080"):
        raise ValueError("Download quality must be 480, 720 or 1080.")
    style = raw.get("subStyle", "bold")
    model = raw.get("whisperModel", config.WHISPER_MODEL)
    camera = raw.get("cameraMode", "track")
    pan_style = str(raw.get("panStyle") or "natural").strip().lower()
    pad_style = str(raw.get("padStyle") or "blur").strip().lower()
    language = str(raw.get("language", "") or "").strip().lower()
    return {"format": fmt, "count": count, "min": mn, "max": mx, "quality": int(quality),
            "download_quality": int(download_quality),
            "sub_style": style if style in SUB_STYLES else "bold",
            "whisper_model": model if model in WHISPER_MODELS else config.WHISPER_MODEL,
            "language": language if language in LANGUAGES else "",
            "camera_mode": camera if camera in ("track", "fixed", "stack") else "track",
            "pan_style": pan_style if pan_style in ("calm", "natural", "dynamic") else "natural",
            "pad_style": pad_style if pad_style in ("blur", "black") else "blur",
            "subtitles": bool(raw.get("subs", True)), "reframe": bool(raw.get("reframe", True)),
            "audio_enhance": bool(raw.get("audio", True)), "ai_pick": bool(raw.get("ai_pick", True))}


# ------------------------------------------------------------------ pages & system
@app.route("/")
def index():
    return render_template("index.html", max_upload_mb=config.MAX_UPLOAD_MB,
                           ext_list=",".join(sorted(config.ALLOWED_EXTENSIONS)),
                           extensions=sorted(e.lstrip(".").upper() for e in config.ALLOWED_EXTENSIONS))


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "phase": 7})


@app.route("/api/system")
def system():
    report = run_system_check()
    return jsonify({"ok": True, "ffmpeg": report["ffmpeg"], "problems": report["problems"],
                    "python": report["python"], "free_gb": report["free_gb"]})


# ------------------------------------------------------------------ YouTube
@app.route("/api/youtube/parse", methods=["POST"])
def youtube_parse():
    data = json_body()
    try:
        video_id = parse_youtube_url(data.get("url", ""))
    except YouTubeURLError as exc:
        return error(str(exc))
    return jsonify({"ok": True, "video": fetch_metadata(video_id)})


@app.route("/api/youtube/fetch", methods=["POST"])
def youtube_fetch_start():
    """Download a YouTube link the user is allowed to use, then analyse it.

    Only videos the user owns or has permission to clip should be used. The
    permission checkbox is required again here, server-side.
    """
    data = json_body()
    try:
        video_id = parse_youtube_url(data.get("url", ""))
    except YouTubeURLError as exc:
        return error(str(exc))
    fmt = data.get("format")
    if fmt not in ("vertical", "landscape"):
        return error("Please choose Short Video or Landscape Video first.")
    try:
        settings = clean_settings(data.get("settings"), fmt)
        attr = clean_attribution(data.get("attribution"))
    except (ValueError, AttributionError) as exc:
        return error(str(exc))
    if not attr["permission"]:
        return error("Please confirm that you own this video or have permission from the owner to clip it.")
    status = check_ffmpeg()
    if not status["ok"]:
        return error(status["error"], 503)
    if not youtube_fetch.is_available():
        return error("YouTube link downloading needs yt-dlp. Run: pip install yt-dlp", 503)

    upload_id = uuid.uuid4().hex
    options = {"upload_id": upload_id, "video_id": video_id,
               "source_url": f"https://www.youtube.com/watch?v={video_id}",
               **settings, "attribution": attr}
    job = jobs.create_job(upload_id, options,
                          stages=[("download", "Downloading from YouTube", True)] + jobs.STAGES,
                          kind="download", client_token=job_client_token(data))
    jobs.start(job["id"], youtube_pipeline.run_youtube_pipeline)
    return jsonify({"ok": True, "job_id": job["id"], "upload_id": upload_id, "video_id": video_id})


# ------------------------------------------------------------------ YouTube account (optional)
def oauth_base_url() -> str:
    """Fixed app address used for the YouTube redirect URI.

    Google only accepts a redirect URI that exactly matches the one registered in the
    Google Cloud console, so this must not follow whichever hostname the browser used
    (localhost vs 127.0.0.1). It always uses the address in config.
    """
    host = config.HOST if config.HOST not in ("", "0.0.0.0", "::") else "127.0.0.1"
    return f"http://{host}:{config.PORT}"


@app.route("/api/youtube/status")
def youtube_status():
    data = youtube_auth.status()
    data["redirect_uri"] = youtube_auth.default_redirect_uri(oauth_base_url())
    data["discover"] = youtube_discover.status(data)
    return jsonify({"ok": True, **data})


@app.route("/api/discover", methods=["GET"])
def discover():
    """Find popular Creative Commons videos with the official YouTube Data API.

    Read-only. Results are cached briefly and every card carries the licence
    note, credit and suggested caption/description. Choosing a card only fills
    in the source; the permission checkbox and the normal clip/render/publish
    flow still apply.
    """
    try:
        result = youtube_discover.search(
            query=request.args.get("q", ""),
            min_views=request.args.get("min_views", 100_000),
            window=request.args.get("window", "90d"),
            duration=request.args.get("duration", "any"),
            max_results=request.args.get("max_results", 18),
            sort=request.args.get("sort", "rising"))
    except youtube_discover.DiscoverError as exc:
        return jsonify({"ok": False, "error": str(exc),
                        "discover": youtube_discover.status()}), 400
    return jsonify(result)


# ------------------------------------------------------------------ Views Engine
@app.route("/api/views/hooks", methods=["GET"])
def views_hooks():
    """Three two-second opening lines grounded in transcript/frames (never the raw title)."""
    transcript = str(request.args.get("transcript") or request.args.get("quote") or "").strip()
    frame_note = str(request.args.get("frame_note") or request.args.get("frame") or "").strip()
    channel = str(request.args.get("channel") or "").strip()
    title = str(request.args.get("title") or "").strip()
    item = {"title": title[:180], "channel": channel[:100]}
    hooks = views_engine.generate_hooks(title=title, channel=channel, transcript=transcript, frame_note=frame_note)
    return jsonify({"ok": True, "hooks": hooks, "item": item, "enough_info": bool(hooks)})


@app.route("/api/views/script", methods=["GET"])
def views_script():
    """Suggested commentary script for a clip (rewrite it in your own words)."""
    title = str(request.args.get("title") or "").strip()
    if not title:
        return error("Enter a clip title or topic first.")
    channel = str(request.args.get("channel") or "").strip()
    try:
        hooks = json.loads(request.args.get("hooks") or "null")
    except ValueError:
        hooks = None
    item = {"title": title[:180], "channel": channel[:100]}
    if isinstance(hooks, list) and len(hooks) == 3 and all(isinstance(h, dict) and h.get("text") for h in hooks):
        item["hooks"] = hooks
    result = views_engine.suggested_script(item)
    key = str(request.args.get("key") or "").strip()
    if key:
        try:
            result["commentary"] = commentary.state(key)
        except commentary.CommentaryError:
            pass
    return jsonify(result)


# ------------------------------ Commentary studio (browser recordings) ----------
@app.route("/api/commentary/<key>", methods=["GET"])
def commentary_state(key):
    try:
        return jsonify({"ok": True, **commentary.state(key)})
    except commentary.CommentaryError as exc:
        return error(str(exc))


@app.route("/api/commentary/<key>", methods=["POST"])
def commentary_upload(key):
    """Save a voiceover or facecam recording made with the browser's MediaRecorder."""
    kind = request.form.get("kind", "")
    try:
        state = commentary.save_recording(key, kind, request.files.get("file"))
    except commentary.CommentaryError as exc:
        return error(str(exc))
    return jsonify({"ok": True, "message": "Recording saved. It will be mixed into clips rendered from this source.",
                    **state})


@app.route("/api/commentary/<key>/active", methods=["POST"])
def commentary_active(key):
    data = json_body()
    try:
        return jsonify({"ok": True, **commentary.set_active(key, str(data.get("filename") or ""))})
    except commentary.CommentaryError as exc:
        return error(str(exc))


@app.route("/api/commentary/<key>/delete", methods=["POST"])
def commentary_delete(key):
    data = json_body()
    try:
        return jsonify({"ok": True, **commentary.delete_recording(key, str(data.get("filename") or ""))})
    except commentary.CommentaryError as exc:
        return error(str(exc))


@app.route("/media/commentary/<key>/<filename>")
def serve_commentary(key, filename):
    path = commentary.file_path(key, filename)
    if path is None:
        abort(404)
    mime = {".mp4": "video/mp4", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
            ".webm": "video/webm"}.get(path.suffix.lower(), "application/octet-stream")
    return send_file(path, conditional=True, mimetype=mime)


# ------------------------------ Auto Create (guided commentary clip) -------------
@app.route("/api/auto/voices")
def auto_voices():
    voices = auto_create.list_tts_voices()
    return jsonify({"ok": True, "voices": voices, "available": bool(voices),
                    "message": "" if voices else auto_create.tts_unavailable_message()})


@app.route("/api/auto/latest")
def auto_latest():
    key = str(request.args.get("key") or "").strip()
    upload_id = str(request.args.get("upload_id") or "").strip()
    if not auto_create.KEY_RE.match(key):
        return error("Pick a video first.")
    return jsonify({"ok": True, "session": auto_create.latest_session(key, upload_id)})


@app.route("/api/auto/create", methods=["POST"])
def auto_create_start():
    data = json_body()
    try:
        return jsonify(auto_create.create_session(data))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>")
def auto_get(sid):
    try:
        return jsonify(auto_create.get_session(sid))
    except auto_create.AutoCreateError as exc:
        return error(str(exc), 404)


@app.route("/api/auto/<sid>/script", methods=["POST"])
def auto_script(sid):
    data = json_body()
    try:
        return jsonify(auto_create.update_script(sid, data))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>/metadata", methods=["POST"])
def auto_metadata(sid):
    data = json_body()
    try:
        return jsonify(auto_create.update_metadata(sid, data))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>/voice", methods=["POST"])
def auto_voice(sid):
    data = json_body()
    try:
        return jsonify(auto_create.request_voice(sid, data))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>/voice/recording", methods=["POST"])
def auto_voice_recording(sid):
    try:
        return jsonify(auto_create.upload_recording(sid, request.files.get("file")))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>/retry", methods=["POST"])
def auto_retry(sid):
    data = json_body()
    try:
        return jsonify(auto_create.retry_step(sid, str(data.get("step") or "")))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>/approve", methods=["POST"])
def auto_approve(sid):
    try:
        return jsonify(auto_create.approve(sid))
    except auto_create.AutoCreateError as exc:
        return error(str(exc))


@app.route("/api/auto/<sid>/publish", methods=["POST"])
def auto_publish(sid):
    """Publish an APPROVED Auto Create preview to the connected YouTube channel."""
    data = json_body()
    state = youtube_auth.status()
    if not state.get("connected"):
        return error("Connect your YouTube channel first.", 401)
    if not state.get("upload_allowed"):
        return error("This YouTube connection does not have upload permission. Disconnect and connect again, "
                     "and accept the upload permission on Google's screen.", 403)
    try:
        info = auto_create.prepare_publish(sid)
    except auto_create.AutoCreateError as exc:
        return error(str(exc))
    privacy = str(data.get("privacy") or "private").strip().lower()
    if privacy not in ("private", "unlisted", "public"):
        return error("Choose private, unlisted or public.")
    options = {"upload_id": info["upload_id"], "filename": info["filename"],
               "title": info["title"], "description": info["description"], "privacy": privacy,
               "made_for_kids": bool(data.get("made_for_kids")), "auto_session": info["id"]}
    job = jobs.create_job(info["upload_id"], options, stages=[("youtube", "Uploading to YouTube", True)],
                          kind="publish", client_token=job_client_token(data))
    jobs.start(job["id"], youtube_upload.run_youtube_upload)
    return jsonify({"ok": True, "job_id": job["id"], "privacy": privacy, "originality": info["originality"]})


@app.route("/media/auto/<sid>/preview")
def serve_auto_preview(sid):
    path = auto_create.preview_path(sid)
    if path is None:
        abort(404)
    return send_file(path, conditional=True, mimetype="video/mp4")


@app.route("/media/auto/<sid>/frames/<name>")
def serve_auto_frame(sid, name):
    path = auto_create.frame_path(sid, name)
    if path is None:
        abort(404)
    return send_file(path, conditional=True, mimetype="image/jpeg")


# ------------------------------ Series builder -----------------------------------
@app.route("/api/series", methods=["GET"])
def series_list():
    return jsonify(views_engine.list_series())


@app.route("/api/series", methods=["POST"])
def series_save():
    data = json_body()
    try:
        return jsonify(views_engine.save_series(data))
    except ValueError as exc:
        return error(str(exc))


@app.route("/api/series/<sid>/delete", methods=["POST"])
def series_delete(sid):
    try:
        return jsonify(views_engine.delete_series(str(sid or "")))
    except ValueError as exc:
        return error(str(exc))


@app.route("/api/series/<sid>/episode", methods=["POST"])
def series_episode(sid):
    data = json_body()
    try:
        return jsonify(views_engine.build_episode(str(sid or ""), data))
    except ValueError as exc:
        return error(str(exc))


# ------------------------------ Originality meter ---------------------------------
@app.route("/api/originality/score", methods=["POST"])
def originality_score():
    data = json_body()
    upload_id = str(data.get("upload_id") or "")
    upload_meta = read_upload_meta(upload_id)
    # The publish form may not know the licence yet: fall back to the selected source.
    if not upload_meta.get("license") and data.get("license") == "creativeCommon":
        upload_meta = {**upload_meta, "license": "creativeCommon"}
    key = str(data.get("key") or "")
    if key and not upload_meta.get("source_video_id"):
        # Only trust a client-supplied source key when the server-side sidecar agrees
        # (its stored source URL names that same video). Otherwise ignore it.
        match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})",
                          str(upload_meta.get("source_url") or ""))
        if match and match.group(1) == key:
            upload_meta = {**upload_meta, "source_video_id": key}
    return jsonify(views_engine.score_originality(upload_id, data, upload_meta))


# ------------------------------ Monetisation tracker ------------------------------
@app.route("/api/monetisation", methods=["GET"])
def monetisation_status():
    force = request.args.get("force") in ("1", "true", "yes")
    try:
        return jsonify({"ok": True, **views_engine.monetisation(force=force)})
    except youtube_auth.YouTubeError as exc:
        return jsonify({"ok": True, "ready": False, "message": str(exc)})


@app.route("/api/monetisation/goal", methods=["POST"])
def monetisation_goal():
    data = json_body()
    try:
        saved = views_engine.set_goal_date(data.get("goal_date") or "")
    except ValueError as exc:
        return error(str(exc))
    try:
        tracker = views_engine.monetisation()
    except Exception:
        app.logger.exception("Could not load the monetisation tracker after saving the goal date")
        return jsonify({"ok": True, **saved, "monetisation": None,
                        "monetisation_error": "Goal date saved, but the tracker could not load right now."})
    return jsonify({"ok": True, **saved, "monetisation": tracker})


@app.route("/oauth/youtube/start")
def youtube_start():
    """Send the browser to Google's consent screen (same tab)."""
    try:
        redirect_uri = youtube_auth.default_redirect_uri(oauth_base_url())
        return redirect(youtube_auth.auth_url(redirect_uri))
    except youtube_auth.YouTubeError as exc:
        return redirect(url_for("index", youtube="error", message=str(exc)) + "#youtube")


@app.route("/oauth/youtube/callback")
def youtube_callback():
    if request.args.get("error"):
        message = request.args.get("error_description") or request.args["error"]
        return redirect(url_for("index", youtube="error", message=message) + "#youtube")
    try:
        youtube_auth.handle_callback(request.args.get("code", ""), request.args.get("state", ""))
        return redirect(url_for("index", youtube="connected") + "#youtube")
    except youtube_auth.YouTubeError as exc:
        return redirect(url_for("index", youtube="error", message=str(exc)) + "#youtube")


@app.route("/api/youtube/disconnect", methods=["POST"])
def youtube_disconnect():
    try:
        return jsonify({"ok": True, **youtube_auth.disconnect()})
    except youtube_auth.YouTubeError as exc:
        return error(str(exc), 500)


@app.route("/api/youtube/upload", methods=["POST"])
def youtube_publish():
    """Publish one already-rendered clip to the connected channel."""
    state = youtube_auth.status()
    if not state.get("connected"):
        return error("Connect your YouTube channel first.", 401)
    if not state.get("upload_allowed"):
        return error("This YouTube connection does not have upload permission. Disconnect and connect again, "
                     "and accept the upload permission on Google's screen.", 403)
    data = json_body()
    upload_id, filename = data.get("upload_id", ""), data.get("filename", "")
    if not ID_RE.match(upload_id) or not youtube_upload.CLIP_FILE_RE.match(filename):
        return error("That clip file is not valid.")
    path = config.OUTPUT_DIR / upload_id / filename
    if not path.is_file():
        return error("The rendered clip no longer exists. Render it again first.", 404)

    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "")).strip()
    creator = str(data.get("creator", "")).strip()
    privacy = data.get("privacy", "private")
    if not title:
        return error("Please enter a YouTube title.")
    if len(title) > 100:
        return error("A YouTube title can be at most 100 characters.")
    if len(description) > 4900:
        return error("The description is too long (YouTube allows about 5000 characters).")
    if not creator or creator.lower() not in description.lower():
        return error("The description must credit the original creator. Keep the generated credit text.")
    if "disclaimer" not in description.lower():
        return error("The description must keep the disclaimer text. Keep the generated description.")
    if privacy not in ("private", "unlisted", "public"):
        return error("Choose private, unlisted or public.")

    # Originality gate: a clip made from a Creative Commons source must contain
    # real added value (voice, edits, text, comparison) before it can be uploaded.
    # The voice signal is checked server-side from the Commentary studio storage.
    upload_meta = read_upload_meta(upload_id)
    if upload_meta.get("license") == "creativeCommon" or data.get("license") == "creativeCommon":
        meta_for_gate = upload_meta if upload_meta.get("license") == "creativeCommon" else {
            **upload_meta, "license": "creativeCommon"}
        originality = views_engine.score_originality(upload_id, data, meta_for_gate)
        if not originality["pass"]:
            return jsonify({"ok": False, "error": originality["message"],
                            "originality": originality}), 400

    options = {"upload_id": upload_id, "filename": filename, "title": title,
               "description": description, "privacy": privacy,
               "made_for_kids": bool(data.get("made_for_kids"))}
    job = jobs.create_job(upload_id, options, stages=[("youtube", "Uploading to YouTube", True)],
                          kind="publish", client_token=job_client_token(data))
    jobs.start(job["id"], youtube_upload.run_youtube_upload)
    return jsonify({"ok": True, "job_id": job["id"]})


# ------------------------------------------------------------------ Viral AI picker (optional)
@app.route("/api/ai/status")
def ai_status():
    return jsonify({"ok": True, **ai_clips.public_config()})


@app.route("/api/ai/settings", methods=["POST"])
def ai_settings():
    try:
        saved = ai_clips.save_config(json_body())
    except ValueError as exc:
        return error(str(exc))
    return jsonify({"ok": True, **saved})


@app.route("/api/ai/test", methods=["POST"])
def ai_test():
    """Test the form values without saving them first (a blank key uses the saved key)."""
    data = json_body()
    cfg = ai_clips.get_config()
    for key in ("provider", "base_url", "model"):
        if str(data.get(key) or "").strip():
            cfg[key] = str(data[key]).strip()
    if str(data.get("api_key") or "").strip():
        cfg["api_key"] = str(data["api_key"]).strip()
    cfg["provider"] = str(cfg.get("provider") or "off").lower()
    cfg["base_url"] = str(cfg.get("base_url") or "").rstrip("/")
    try:
        result = ai_clips.test_connection(cfg)
    except ai_clips.AIClipError as exc:
        return error(str(exc))
    return jsonify({"ok": True, **result})


# ------------------------------------------------------------------ attribution
@app.route("/api/attribution/preview", methods=["POST"])
def attribution_preview():
    data = json_body()
    try:
        attr = clean_attribution(data)
    except AttributionError as exc:
        return error(str(exc))
    return jsonify({"ok": True, "description": build_description(attr)})


# ------------------------------------------------------------------ upload
@app.route("/api/upload", methods=["POST"])
def upload():
    cleanup_old_files()
    need = request.content_length or 0
    if need and shutil.disk_usage(config.UPLOAD_DIR).free < need * 2.5 + 500 * 1024 * 1024:
        return error("Not enough free disk space for this video (clips and audio need extra room). "
                     "Free up some space or use the 'Delete my files' button in Settings.", 507)
    file = request.files.get("video")
    if file is None or not file.filename:
        return error("No file was received. Please choose a video file.")

    ext = Path(file.filename).suffix.lower()
    if ext not in config.ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(config.ALLOWED_EXTENSIONS))
        return error(f"Unsupported file type '{ext or 'none'}'. Allowed: {allowed}")

    upload_id = uuid.uuid4().hex
    dest = config.UPLOAD_DIR / f"{upload_id}{ext}"
    try:
        file.save(dest)
    except Exception as exc:  # disk full, permissions, etc.
        dest.unlink(missing_ok=True)
        return error(f"Could not save the file: {exc}", 500)

    # Verify it is a real, readable video (catches corrupted or renamed files).
    try:
        meta = probe_video(dest)
    except FFmpegMissingError as exc:
        dest.unlink(missing_ok=True)
        return error(str(exc), 503)
    except VideoInvalidError as exc:
        dest.unlink(missing_ok=True)
        return error(str(exc))

    info = {"upload_id": upload_id, "original_name": Path(file.filename).name[:200],
            "size_bytes": dest.stat().st_size, "uploaded_at": time.time(), "video": meta}
    (config.UPLOAD_DIR / f"{upload_id}.json").write_text(json.dumps(info), encoding="utf-8")
    return jsonify({"ok": True, "upload": {**info, "preview_url": f"/media/uploads/{upload_id}"}})


@app.route("/media/uploads/<upload_id>")
def serve_upload(upload_id):
    path = find_upload(upload_id)
    if path is None:
        abort(404)
    return send_file(path, conditional=True)  # conditional = supports video seeking


@app.route("/api/uploads")
def list_uploads():
    """Videos still stored on this computer, so they can be clipped again after a reload."""
    items, seen = [], set()
    for meta_file in config.UPLOAD_DIR.glob("*.json"):
        upload_id = meta_file.stem
        if upload_id in seen or not ID_RE.match(upload_id):
            continue
        video = find_upload(upload_id)
        if video is None:
            continue
        try:
            info = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        seen.add(upload_id)
        items.append(upload_entry(upload_id, video, info))
    # Older downloads may have a video file but no sidecar JSON.
    try:
        candidates = list(config.UPLOAD_DIR.iterdir())
    except OSError:
        candidates = []
    for video in candidates:
        upload_id = video.stem
        if (upload_id in seen or not ID_RE.match(upload_id)
                or video.suffix.lower() not in config.ALLOWED_EXTENSIONS):
            continue
        seen.add(upload_id)
        items.append(upload_entry(upload_id, video, {}))
    items.sort(key=lambda x: x.get("uploaded_at") or 0, reverse=True)
    return jsonify({"ok": True, "uploads": items})


@app.route("/api/uploads/<upload_id>/renders", methods=["POST"])
def sync_renders(upload_id):
    """Remember which rendered files belong to the browser's current clip sets.

    The browser sends the filenames shown on its Short and Landscape cards.
    Any MP4 that is no longer referenced by either set is superseded and is
    deleted once no job for this upload is running. Fresh files that the old
    manifest did not know about are kept for a grace period, so a file that a
    just-started render is still writing can never be mistaken for an orphan.
    """
    if not ID_RE.match(upload_id) or find_upload(upload_id) is None:
        return error("Uploaded video not found.", 404)
    data = json_body()
    raw = data.get("formats")
    if not isinstance(raw, dict):
        return error("The rendered clip list is invalid.")
    requested = {}
    for fmt in RENDER_FORMATS:
        names = raw.get(fmt) or []
        if not isinstance(names, list) or len(names) > 60:
            return error("The rendered clip list is invalid.")
        for name in names:
            if not isinstance(name, str) or not CLIP_FILE_RE.match(name):
                return error("A rendered clip name is invalid.")
        requested[fmt] = names

    folder = config.OUTPUT_DIR / upload_id
    with _RENDER_MANIFEST_LOCK:
        old = load_render_manifest(upload_id)
        old_formats = old["formats"] if old else {fmt: [] for fmt in RENDER_FORMATS}
        current = {}
        for fmt in RENDER_FORMATS:
            kept = []
            for name in requested[fmt]:
                if name not in kept and (folder / name).is_file():
                    kept.append(name)
            current[fmt] = kept
        if old is None or current != old_formats:
            _write_render_manifest(upload_id, current)     # only real changes reset the folder's cleanup clock

        keep = {name for names in current.values() for name in names}
        previously_owned = {name for names in old_formats.values() for name in names}
        removed = []
        if not jobs.active_for_upload(upload_id):
            cutoff = time.time() - RENDER_PRUNE_GRACE_SECONDS
            for path in folder.glob("*.mp4"):
                if path.name in keep or not CLIP_FILE_RE.match(path.name):
                    continue
                try:
                    if path.name not in previously_owned and path.stat().st_mtime > cutoff:
                        continue
                    path.unlink()
                    removed.append(path.name)
                except OSError:
                    pass
        count = _count_manifest_renders(upload_id, load_render_manifest(upload_id))
    return jsonify({"ok": True, "rendered_clips": count, "removed": removed})


# ------------------------------------------------------------------ jobs
@app.route("/api/jobs", methods=["POST"])
def create_job():
    data = json_body()
    upload_id = data.get("upload_id", "")
    if find_upload(upload_id) is None:
        return error("Uploaded video not found. Please upload it again.", 404)
    fmt = data.get("format")
    if fmt not in ("vertical", "landscape"):
        return error("Please choose Short Video or Landscape Video first.")
    try:
        settings = clean_settings(data.get("settings"), fmt)
        attr = clean_attribution(data.get("attribution"))
    except (ValueError, AttributionError) as exc:
        return error(str(exc))
    if not attr["permission"]:
        return error("Please confirm that you own this video or have permission from the owner to clip it.")

    status = check_ffmpeg()
    if not status["ok"]:
        return error(status["error"], 503)

    save_upload_meta(upload_id, creator=attr["creator"], title=attr["title"],
                     source_url=attr["source_url"], license=attr["license"])
    job = jobs.create_job(upload_id, {"upload_id": upload_id, **settings, "attribution": attr},
                          kind="analysis", client_token=job_client_token(data))
    jobs.start(job["id"], run_pipeline)
    return jsonify({"ok": True, "job_id": job["id"]})


@app.route("/api/jobs/active")
def active_jobs():
    """Jobs that are still queued or running, so a reloaded page can show them and offer Cancel."""
    items = jobs.active()
    return jsonify({"ok": True, "count": len(items), "jobs": items})


@app.route("/api/jobs/by-token/<token>")
def job_by_token(token):
    """Find a job from the request token the browser saved before sending its POST."""
    if not ID_RE.match(token):
        return error("Not found.", 404)
    job = jobs.find_by_token(token)
    if job is None:
        return error("Job not found.", 404)
    return jsonify({"ok": True, "job": job})


@app.route("/api/jobs/<job_id>")
def job_status(job_id):
    if not ID_RE.match(job_id):
        return error("Not found.", 404)
    job = jobs.get_job(job_id)
    if job is None:
        return error("Job not found (the server may have been restarted).", 404)
    return jsonify({"ok": True, "job": job})


@app.route("/api/analysis/<upload_id>/rerank", methods=["POST"])
def rerank(upload_id):
    """Re-rank using the saved analysis (fast, no re-transcribing). Used by 'Regenerate suggestions'."""
    if find_upload(upload_id) is None:
        return error("Uploaded video not found.", 404)
    data = json_body()
    fmt = data.get("format") if data.get("format") in ("vertical", "landscape") else "vertical"
    try:
        settings = clean_settings(data.get("settings"), fmt)
        if not data.get("attribution"):
            return error("Please add the original creator's name and confirm you have permission to clip it.")
        attr = clean_attribution(data["attribution"])
        if not attr["permission"]:
            return error("Please confirm that you own this video or have permission from the owner to clip it.")
        save_upload_meta(upload_id, creator=attr["creator"], title=attr["title"],
                         source_url=attr["source_url"], license=attr["license"])
        exclude = [[float(a), float(b)] for a, b in (data.get("exclude") or [])][:100]
        result = rank(upload_id, settings, attribution=attr, exclude=exclude,
                      use_ai=settings.get("ai_pick", True))
    except FileNotFoundError as exc:
        return error(str(exc), 404)
    except (ValueError, TypeError, AttributionError) as exc:
        return error(str(exc))
    return jsonify({"ok": True, **result})


# ------------------------------------------------------------------ Phase 4: framing, frames, rendering, downloads
def source_info(upload_id):
    """(video_path, width, height, duration) for an upload, or None."""
    path = find_upload(upload_id)
    if path is None:
        return None
    meta = probe_video(path)
    return path, meta["width"], meta["height"], meta["duration"]


@app.route("/api/framing", methods=["POST"])
def framing():
    """Find the speaker(s) for a clip so the Edit window can show where the camera will point."""
    data = json_body()
    try:
        info = source_info(data.get("upload_id", ""))
        if info is None:
            return error("Uploaded video not found.", 404)
        path, w, h, dur = info
        start, end = float(data["start"]), float(data["end"])
        if not (0 <= start < end <= dur + 1):
            return error("Invalid clip times.")
        fmt = data.get("format") if data.get("format") in ("vertical", "landscape") else "vertical"
        zoom = min(4.0, max(1.0, float(data.get("zoom") or 1.0)))
        pan_style = str(data.get("panStyle") or "natural").lower()
        if pan_style not in ("calm", "natural", "dynamic"):
            pan_style = "natural"
        mode = data.get("mode") or data.get("cameraMode") or "track"
        end = min(end, dur)
        sentences = []
        try:
            analysis = json.loads((config.WORK_DIR / Path(path).stem / "analysis.json").read_text(encoding="utf-8"))
            sentences = analysis.get("sentences") or []
        except (OSError, ValueError):
            pass
        plan = plan_framing(path, start, end, w, h, fmt, zoom=zoom, pan_style=pan_style,
                            sentences=sentences, stack_mode=(mode == "stack"),
                            sample_fps=min(3.0, 150.0 / max(1.0, end - start)), path_fps=10.0)
        keys = ("cx", "cy", "zoom", "note", "people", "track_useful", "path_preview", "backend",
                "stack", "stack_available", "cuts", "pans")
        return jsonify({"ok": True, **{k: plan.get(k) for k in keys}})
    except (KeyError, TypeError, ValueError):
        return error("Invalid request.")
    except Exception as exc:
        return error(f"Automatic framing failed: {exc}", 500)


@app.route("/api/frame/<upload_id>")
def frame(upload_id):
    """One JPEG frame from the source video (used by the Edit window to position the crop)."""
    path = find_upload(upload_id)
    if path is None:
        abort(404)
    try:
        t = max(0.0, float(request.args.get("t", 0)))
        ffmpeg, _ = _require_tools()
    except (ValueError, FFmpegMissingError) as exc:
        return error(str(exc))
    proc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{t:.2f}", "-i", str(path),
                           "-frames:v", "1", "-vf", "scale=720:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                          capture_output=True, timeout=60, creationflags=_NO_WINDOW)
    if proc.returncode != 0 or not proc.stdout:
        return error("Could not read a preview frame at that time.", 500)
    return Response(proc.stdout, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


def clean_clips(raw, duration):
    if not isinstance(raw, list) or not raw:
        raise ValueError("Select at least one clip to render.")
    if len(raw) > 30:
        raise ValueError("Too many clips at once (maximum 30).")
    clips, seen = [], set()
    for c in raw:
        try:
            idx, start, end = int(c["index"]), float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("A clip has invalid data.")
        if not 1 <= idx <= 999 or idx in seen:
            raise ValueError("Clip numbers are invalid or repeated.")
        if not (0 <= start < end <= duration + 0.5):
            raise ValueError(f"Clip {idx}: start/end must be inside the video (0 - {duration:.0f}s).")
        if not 3 <= end - start <= 600:
            raise ValueError(f"Clip {idx}: length must be between 3 and 600 seconds.")
        cam = c.get("camera") or {}
        try:
            zoom = min(4.0, max(1.0, float(cam.get("zoom") or 1.0)))
            cx = None if cam.get("cx") is None else min(1.0, max(0.0, float(cam["cx"])))
            cy = None if cam.get("cy") is None else min(1.0, max(0.0, float(cam["cy"])))
        except (TypeError, ValueError):
            raise ValueError(f"Clip {idx}: the crop settings are invalid.")
        keyframes = []
        if cam.get("mode") == "manual":
            raw_keys = cam.get("keyframes")
            if not isinstance(raw_keys, list) or not raw_keys:
                raise ValueError(f"Clip {idx}: add at least one camera keyframe before rendering.")
            if len(raw_keys) > 40:
                raise ValueError(f"Clip {idx}: too many camera keyframes (maximum 40).")
            for key in raw_keys:
                try:
                    t = float(key.get("t"))
                    kx = min(1.0, max(0.0, float(key.get("cx"))))
                    ky = min(1.0, max(0.0, float(key.get("cy"))))
                    kz = key.get("z")
                    kz = None if kz in (None, "") else min(4.0, max(1.0, float(kz)))
                except (AttributeError, TypeError, ValueError):
                    raise ValueError(f"Clip {idx}: a camera keyframe is invalid.")
                if not (0 <= t <= end - start + 0.05):
                    raise ValueError(f"Clip {idx}: a camera keyframe is outside the clip.")
                item = {"t": round(t, 2), "cx": round(kx, 4), "cy": round(ky, 4)}
                if kz is not None:
                    item["z"] = round(kz, 3)
                keyframes.append(item)
            keyframes.sort(key=lambda k: k["t"])
        mode = cam.get("mode") if cam.get("mode") in ("track", "fixed", "stack", "manual") else None
        style = c.get("sub_style")
        pad = c.get("pad_style")
        title = re.sub(r"[\x00-\x1f\x7f]", " ", str(c.get("title") or "")).strip()[:120]
        seen.add(idx)
        clips.append({"index": idx, "start": start, "end": min(end, duration), "sub_style": style if style in SUB_STYLES else None,
                      "pad_style": pad if pad in ("blur", "black") else None,
                      "title": title, "camera": {"mode": mode, "zoom": zoom, "cx": cx, "cy": cy,
                                                 "keyframes": keyframes or None}})
    return clips


@app.route("/api/render", methods=["POST"])
def render():
    data = json_body()
    upload_id = data.get("upload_id", "")
    path = find_upload(upload_id)
    if path is None:
        return error("Uploaded video not found. Please upload it again.", 404)
    fmt = data.get("format")
    if fmt not in ("vertical", "landscape"):
        return error("Please choose Short Video or Landscape Video first.")
    try:
        settings = clean_settings(data.get("settings"), fmt)
        attr = clean_attribution(data.get("attribution"))
        if not attr["permission"]:
            return error("Please confirm that you own this video or have permission from the owner to clip it.")
        status = check_ffmpeg()
        if not status["ok"]:
            return error(status["error"], 503)
        clips = clean_clips(data.get("clips"), probe_video(path)["duration"])
    except (ValueError, AttributionError, VideoInvalidError) as exc:
        return error(str(exc))
    job = jobs.create_job(upload_id, {"upload_id": upload_id, **settings, "attribution": attr, "clips": clips},
                          stages=render_stages(clips), kind="render", client_token=job_client_token(data))
    jobs.start(job["id"], run_render)
    return jsonify({"ok": True, "job_id": job["id"]})


@app.route("/media/outputs/<upload_id>/<filename>")
def serve_output(upload_id, filename):
    if not ID_RE.match(upload_id) or not CLIP_FILE_RE.match(filename):
        abort(404)
    path = config.OUTPUT_DIR / upload_id / filename
    if not path.is_file():
        abort(404)
    if request.args.get("download"):
        return send_file(path, as_attachment=True, download_name=filename, mimetype="video/mp4")
    return send_file(path, conditional=True, mimetype="video/mp4")


@app.route("/api/zip/<upload_id>")
def download_zip(upload_id):
    """Download several rendered clips as one ZIP: /api/zip/<id>?files=a.mp4,b.mp4"""
    if not ID_RE.match(upload_id):
        abort(404)
    names = [n for n in request.args.get("files", "").split(",") if n]
    if len(names) > 30:
        return error("Too many clips at once (maximum 30).")
    if not names or not all(CLIP_FILE_RE.match(n) for n in names):
        return error("No valid clips selected.")
    paths = [config.OUTPUT_DIR / upload_id / n for n in names]
    if not all(p.is_file() for p in paths):
        return error("Some clips no longer exist. Please render them again.", 404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:      # MP4 is already compressed
        for p in paths:
            zf.write(p, p.name)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="clips.zip", mimetype="application/zip")


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    if not ID_RE.match(job_id):
        return error("Not found.", 404)
    if not jobs.cancel(job_id):
        return error("This job is not running (it may have already finished).", 409)
    return jsonify({"ok": True})


@app.route("/api/cleanup", methods=["POST"])
def cleanup_everything():
    """Delete all uploaded videos, working files and rendered clips right now."""
    if jobs.any_active():
        return error("A job is still running. Cancel it or wait for it to finish first.", 409)
    freed, removed = 0, 0
    for folder in (config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR):
        for f in folder.iterdir():
            if f.name == ".gitkeep":
                continue
            try:
                size = sum(p.stat().st_size for p in f.rglob("*") if p.is_file()) if f.is_dir() else f.stat().st_size
                shutil.rmtree(f) if f.is_dir() else f.unlink()
                freed += size
                removed += 1
            except OSError:
                pass
    commentary.cleanup_all()
    auto_create.cleanup_all()
    return jsonify({"ok": True, "removed": removed, "freed_mb": round(freed / 1024 / 1024, 1)})


@app.errorhandler(413)
def too_large(_):
    return error(f"File too large. The maximum size is {config.MAX_UPLOAD_MB} MB.", 413)


@app.errorhandler(404)
def not_found(_):
    if request.path.startswith(("/api/", "/media/")):
        return error("Not found.", 404)
    return "Page not found", 404


@app.errorhandler(405)
def bad_method(_):
    return error("That action is not allowed here.", 405)


@app.errorhandler(Exception)
def unexpected(exc):
    """Never show a raw crash page: API calls get a clear JSON message."""
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        if exc.code and request.path.startswith(("/api/", "/media/")):
            return error(exc.description or "Request rejected.", exc.code)
        return exc
    ref = uuid.uuid4().hex[:8]
    app.logger.exception("Unexpected error [%s]", ref)
    if request.path.startswith(("/api/", "/media/")):
        return error(f"Something went wrong on the server (reference {ref}). Check the command window for details.", 500)
    return f"Something went wrong (reference {ref}). Check the command window for details.", 500


if __name__ == "__main__":
    cleanup_old_files()
    print_report(run_system_check())
    url = f"http://{config.HOST}:{config.PORT}"
    print(f"  ClipForge is running. Open {url} in your browser.  (Press Ctrl+C to stop)\n")
    if config.OPEN_BROWSER:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    app.run(host=config.HOST, port=config.PORT, debug=config.DEBUG, threaded=True)
