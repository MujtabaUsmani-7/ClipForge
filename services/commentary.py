"""Commentary studio storage: voiceover / facecam recordings made inside ClipForge.

Recordings are keyed by the Creative Commons source video ID (or an upload ID),
so a recording made before the source is downloaded is still found when the
downloaded clip is rendered and published.

Each recording is validated with ffprobe (it must contain the right streams)
and stored under ``views/commentary/<key>/``. The metadata JSON remembers which
recording is active; the active one is mixed into rendered clips and counted
by the originality meter.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import config
from services.video_processor import FFmpegMissingError, _NO_WINDOW, _require_tools

KEY_RE = re.compile(r"^[A-Za-z0-9_-]{11,32}$")
FILENAME_RE = re.compile(r"^(voice|face)_\d{13}\.(webm|mp4|m4a|ogg)$")
KINDS = ("voice", "face")
MAX_RECORDINGS_PER_KEY = 8
MAX_SECONDS = 900                 # 15 minutes is plenty for a short-form commentary
MAX_BYTES = 200 * 1024 * 1024

_LOCK = threading.RLock()


class CommentaryError(ValueError):
    """A clear message that can be shown in the studio."""


def _folder(key: str) -> Path:
    if not KEY_RE.match(key or ""):
        raise CommentaryError("That source key is not valid.")
    return config.VIEWS_DIR / "commentary" / key


def _meta_path(key: str) -> Path:
    return _folder(key) / "meta.json"


def _read_meta(key: str) -> dict:
    path = _meta_path(key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    recordings = data.get("recordings") if isinstance(data.get("recordings"), list) else []
    clean = []
    for rec in recordings:
        if isinstance(rec, dict) and FILENAME_RE.match(str(rec.get("filename") or "")):
            clean.append(rec)
    active = str(data.get("active") or "")
    if active and not any(r["filename"] == active for r in clean):
        active = ""
    return {"active": active, "recordings": clean}


def _write_meta(key: str, meta: dict):
    folder = _folder(key)
    folder.mkdir(parents=True, exist_ok=True)
    path = _meta_path(key)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    tmp.replace(path)


def _extension_for(mime: str) -> str:
    mime = str(mime or "").lower()
    if "mp4" in mime:
        return "mp4"
    if "ogg" in mime:
        return "ogg"
    return "webm"


def _probe(path: Path) -> dict:
    """Return {'duration', 'has_audio', 'has_video'} using ffprobe, or raise."""
    try:
        _, ffprobe = _require_tools()
    except FFmpegMissingError as exc:
        raise CommentaryError(str(exc))
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, timeout=60, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CommentaryError(f"Could not check the recording: {exc}")
    if proc.returncode != 0:
        raise CommentaryError("The recording could not be read. Please try recording again.")
    try:
        info = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        info = {}
    streams = info.get("streams") or []
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {"duration": round(duration, 2),
            "has_audio": any(s.get("codec_type") == "audio" for s in streams),
            "has_video": any(s.get("codec_type") == "video" for s in streams)}


def _public(key: str, meta: dict) -> dict:
    folder = _folder(key)
    active = meta.get("active") or ""
    recordings = []
    for rec in meta.get("recordings") or []:
        name = rec["filename"]
        if not (folder / name).is_file():
            continue
        recordings.append({
            "filename": name,
            "kind": rec.get("kind") or name.split("_", 1)[0],
            "size_bytes": int(rec.get("size_bytes") or 0),
            "duration": float(rec.get("duration") or 0),
            "mime": rec.get("mime") or "",
            "created_at": rec.get("created_at") or 0,
            "url": f"/media/commentary/{key}/{name}",
            "active": name == active,
        })
    return {"key": key, "active": active, "recordings": recordings}


def state(key: str) -> dict:
    with _LOCK:
        return _public(key, _read_meta(key))


def save_recording(key: str, kind: str, file_storage) -> dict:
    """Validate and store one browser recording, making it the active one."""
    if kind not in KINDS:
        raise CommentaryError("Choose voiceover or facecam.")
    if not KEY_RE.match(key or ""):
        raise CommentaryError("Pick a clip in the Views Engine before recording.")
    if file_storage is None or not getattr(file_storage, "filename", ""):
        raise CommentaryError("No recording was received.")
    folder = _folder(key)
    folder.mkdir(parents=True, exist_ok=True)
    mime = str(getattr(file_storage, "mimetype", "") or "")
    ext = _extension_for(mime or file_storage.filename)
    stamp = int(time.time() * 1000)
    final_name = f"{kind}_{stamp:013d}.{ext}"
    if not FILENAME_RE.match(final_name):
        raise CommentaryError("Could not name the recording.")
    tmp = folder / f"tmp_{uuid.uuid4().hex}.{ext}"
    try:
        file_storage.save(tmp)
        size = tmp.stat().st_size
        if size <= 0:
            raise CommentaryError("The recording is empty.")
        if size > MAX_BYTES:
            raise CommentaryError("The recording is too large (maximum 200 MB).")
        info = _probe(tmp)
        if info["duration"] < 0.2:
            raise CommentaryError("The recording is too short. Record at least a second.")
        if info["duration"] > MAX_SECONDS:
            raise CommentaryError("The recording is too long (maximum 15 minutes).")
        if not info["has_audio"]:
            raise CommentaryError("The recording has no microphone audio. Check your microphone and record again.")
        if kind == "face" and not info["has_video"]:
            raise CommentaryError("The facecam recording has no camera video. Check your camera and record again.")
        final = folder / final_name
        if final.exists():
            final_name = f"{kind}_{stamp + 1:013d}.{ext}"
            final = folder / final_name
        tmp.replace(final)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    with _LOCK:
        meta = _read_meta(key)
        rec = {"filename": final_name, "kind": kind, "size_bytes": size,
               "duration": info["duration"], "mime": mime or f"video/{ext}",
               "created_at": time.time()}
        meta["recordings"].append(rec)
        # Keep the studio light: drop the oldest recordings beyond the limit.
        while len(meta["recordings"]) > MAX_RECORDINGS_PER_KEY:
            old = meta["recordings"].pop(0)
            try:
                (folder / old["filename"]).unlink(missing_ok=True)
            except OSError:
                pass
        meta["active"] = final_name
        _write_meta(key, meta)
        return _public(key, meta)


def save_generated(key: str, kind: str, src_path, mime: str = "", generated: bool = True) -> dict:
    """Store a server-side produced voiceover (AI TTS or an Auto Create take).

    The file is copied into the normal recordings folder and made active, so the
    originality meter's server-side voice check and normal renders see it too.
    ``generated=False`` marks the user's own recorded take (not AI speech).
    """
    if kind not in KINDS:
        raise CommentaryError("Choose voiceover or facecam.")
    if not KEY_RE.match(key or ""):
        raise CommentaryError("That source key is not valid.")
    src = Path(src_path)
    if not src.is_file():
        raise CommentaryError("The generated voiceover file is missing.")
    src_ext = src.suffix.lower().lstrip(".")
    ext = src_ext if src_ext in ("webm", "mp4", "m4a", "ogg") else _extension_for(mime)
    if ext not in ("webm", "mp4", "m4a", "ogg"):
        ext = "m4a"
    folder = _folder(key)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)
    final_name = f"{kind}_{stamp:013d}.{ext}"
    final = folder / final_name
    if final.exists():
        final_name = f"{kind}_{stamp + 1:013d}.{ext}"
        final = folder / final_name
    try:
        shutil.copyfile(src, final)
    except OSError as exc:
        raise CommentaryError(f"Could not save the generated voiceover: {exc}")
    try:
        info = _probe(final)
        if info["duration"] < 0.2:
            raise CommentaryError("The voiceover is too short.")
        if info["duration"] > MAX_SECONDS:
            raise CommentaryError("The voiceover is too long (maximum 15 minutes).")
        if not info["has_audio"]:
            raise CommentaryError("The voiceover has no audio track.")
        if kind == "face" and not info["has_video"]:
            raise CommentaryError("The facecam recording has no video.")
    except Exception:
        try:
            final.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    with _LOCK:
        meta = _read_meta(key)
        rec = {"filename": final_name, "kind": kind, "size_bytes": final.stat().st_size,
               "duration": info["duration"], "mime": mime or ("audio/mp4" if ext == "m4a" else f"audio/{ext}"),
               "generated": bool(generated), "created_at": time.time()}
        meta["recordings"].append(rec)
        while len(meta["recordings"]) > MAX_RECORDINGS_PER_KEY:
            old = meta["recordings"].pop(0)
            if old["filename"] != final_name:
                try:
                    (folder / old["filename"]).unlink(missing_ok=True)
                except OSError:
                    pass
        meta["active"] = final_name
        _write_meta(key, meta)
        return _public(key, meta)


def set_active(key: str, filename: str) -> dict:
    with _LOCK:
        meta = _read_meta(key)
        if filename and not any(r["filename"] == filename for r in meta["recordings"]):
            raise CommentaryError("That recording no longer exists.")
        meta["active"] = filename or ""
        _write_meta(key, meta)
        return _public(key, meta)


def delete_recording(key: str, filename: str) -> dict:
    if not FILENAME_RE.match(filename or ""):
        raise CommentaryError("That recording name is not valid.")
    with _LOCK:
        meta = _read_meta(key)
        meta["recordings"] = [r for r in meta["recordings"] if r["filename"] != filename]
        try:
            (_folder(key) / filename).unlink(missing_ok=True)
        except OSError:
            pass
        if meta.get("active") == filename:
            meta["active"] = meta["recordings"][-1]["filename"] if meta["recordings"] else ""
        _write_meta(key, meta)
        return _public(key, meta)


def file_path(key: str, filename: str):
    """Absolute path for serving one recording, or None if it is not valid."""
    if not KEY_RE.match(key or "") or not FILENAME_RE.match(filename or ""):
        return None
    path = _folder(key) / filename
    try:
        return path if path.is_file() and path.resolve().parent == _folder(key).resolve() else None
    except OSError:
        return None


def active_for(upload_id: str, upload_meta=None):
    """The active recording that belongs to an upload (via its source video or its own ID)."""
    keys = []
    meta = upload_meta if isinstance(upload_meta, dict) else {}
    vid = str(meta.get("source_video_id") or "")
    if KEY_RE.match(vid):
        keys.append(vid)
    if KEY_RE.match(upload_id or "") and upload_id not in keys:
        keys.append(upload_id)
    for key in keys:
        try:
            with _LOCK:
                info = _read_meta(key)
            name = info.get("active") or ""
            if not name:
                continue
            rec = next((r for r in info["recordings"] if r["filename"] == name), None)
            path = file_path(key, name)
            if rec and path:
                return {"key": key, "filename": name, "kind": rec.get("kind") or "voice",
                        "duration": rec.get("duration") or 0, "path": str(path),
                        "generated": bool(rec.get("generated"))}
        except (OSError, CommentaryError):
            continue
    return None


def cleanup_old(cutoff: float):
    """Delete recordings older than the cutoff (mirrors the app's 24-hour file rule)."""
    root = config.VIEWS_DIR / "commentary"
    if not root.is_dir():
        return
    for folder in root.iterdir():
        if not folder.is_dir() or not KEY_RE.match(folder.name):
            continue
        try:
            newest = max((p.stat().st_mtime for p in folder.iterdir()), default=0)
            if newest < cutoff:
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


def cleanup_all():
    root = config.VIEWS_DIR / "commentary"
    if root.is_dir():
        import shutil
        for folder in root.iterdir():
            try:
                shutil.rmtree(folder) if folder.is_dir() else folder.unlink()
            except OSError:
                pass
