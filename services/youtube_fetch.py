"""Optional YouTube link download for videos the user owns or has permission to clip.

This is the only place in ClipForge that downloads a video stream from YouTube.
It is only called after the user confirms, on the page, that they own the video
or have the owner's permission. Uploading the original file is always the safer
option and works for private, age-restricted and members-only videos.

Uses yt-dlp, an optional dependency. If it is not installed, the app still works
with uploaded files and shows a clear message instead.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import config

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
MAX_HEIGHTS = (720, 480)          # 1080 is the default and means "best available"


class YouTubeFetchError(RuntimeError):
    """A clear message that can be shown to the user."""


class Cancelled(RuntimeError):
    """Raised when the user cancels during a download."""


def is_available() -> bool:
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return False
    return True


def _ffmpeg_dir():
    """Point yt-dlp at the local FFmpeg folder when it is not on PATH."""
    if config.FFMPEG_DIR:
        return str(config.FFMPEG_DIR)
    for folder in config.LOCAL_FFMPEG_DIRS:
        folder = Path(folder)
        if (folder / "ffmpeg.exe").is_file() or (folder / "ffmpeg").is_file():
            return str(folder)
    return None


def _human_size(size) -> str:
    try:
        size = float(size)
    except (TypeError, ValueError):
        return "unknown size"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return "unknown size"


def _caused_by_cancel(exc) -> bool:
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, Cancelled):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _friendly_error(exc) -> str:
    text = ANSI.sub("", str(exc or "")).strip()
    lower = text.lower()
    if "sign in to confirm" in lower or "not a bot" in lower:
        return ("YouTube asked for a sign-in check for this video. Try again later, or upload the "
                "video file instead.")
    if "private video" in lower or "video is private" in lower:
        return "This video is private. Upload the file instead, or use a video you own."
    if "age" in lower and ("restrict" in lower or "confirm your age" in lower):
        return "This video is age-restricted and cannot be downloaded here. Upload the file instead."
    if "members-only" in lower or "join this channel" in lower or "premium" in lower:
        return "This video is members-only or paid. Upload the file instead."
    if "not available in your country" in lower or "geo" in lower and "block" in lower:
        return "This video is blocked in your country, so it cannot be downloaded here."
    if "live" in lower and ("stream" in lower or "event" in lower):
        return "Live streams cannot be downloaded. Wait until the stream ends, or upload the file."
    if "http error 429" in lower or "too many requests" in lower:
        return "YouTube is rate-limiting downloads right now. Wait a few minutes and try again."
    if "unsupported url" in lower:
        return "That YouTube link is not supported. Paste a normal video or Shorts link."
    if "requested format is not available" in lower:
        return ("YouTube did not offer the selected download quality for this link. "
                "Try 'Best available' or upload the file instead.")
    return f"YouTube download failed: {text[:300] or 'unknown error'}"


def _find_output(upload_id: str) -> Path:
    candidates = [p for p in config.UPLOAD_DIR.glob(f"{upload_id}.*")
                  if p.is_file() and p.suffix.lower() in config.ALLOWED_EXTENSIONS]
    if not candidates:
        raise YouTubeFetchError("YouTube did not produce a video file. Try again, or upload the file instead.")
    # Prefer the final merged file, then an MP4, then the largest remaining file.
    candidates.sort(key=lambda p: (p.stem != upload_id, p.suffix.lower() != ".mp4", -p.stat().st_size))
    return candidates[0]


def cleanup(upload_id: str):
    """Remove a partial download and its temporary files."""
    for path in config.UPLOAD_DIR.glob(f"{upload_id}*"):
        if path.is_file() and path.suffix.lower() != ".json":
            try:
                path.unlink()
            except OSError:
                pass


def _stream_label(data: dict) -> str:
    info = data.get("info_dict") or {}
    if info.get("vcodec") == "none":
        return "audio"
    if info.get("acodec") == "none":
        return "video"
    return "video"


def _validate_info(info: dict):
    if not isinstance(info, dict):
        raise YouTubeFetchError("YouTube did not return video information.")
    if info.get("_type") == "playlist":
        raise YouTubeFetchError("Playlists are not supported. Paste a link to one video.")
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise YouTubeFetchError("Live streams cannot be downloaded. Wait until the stream ends, or upload the file.")
    duration = info.get("duration")
    if duration:
        if duration < config.MIN_VIDEO_SECONDS:
            raise YouTubeFetchError(f"This video is too short ({int(duration)}s). "
                                    f"The minimum is {config.MIN_VIDEO_SECONDS} seconds.")
        if duration > config.MAX_VIDEO_HOURS * 3600:
            raise YouTubeFetchError(f"This video is too long ({duration / 3600:.1f} hours). "
                                    f"The maximum is {config.MAX_VIDEO_HOURS} hours.")
    if info.get("age_limit"):
        raise YouTubeFetchError("This video is age-restricted and cannot be downloaded here. "
                                "Upload the file instead.")
    if info.get("availability") in ("private", "premium_only", "subscriber_only", "needs_auth"):
        raise YouTubeFetchError("This video is private, members-only or needs a sign-in. "
                                "Upload the file instead.")


def _base_options(upload_id: str, max_height: int = 1080) -> dict:
    try:
        height = int(max_height)
    except (TypeError, ValueError):
        height = 1080
    height = height if height in MAX_HEIGHTS else 1080
    options = {
        "outtmpl": str(config.UPLOAD_DIR / f"{upload_id}.%(ext)s"),
        "format": (f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                   f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "overwrites": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "prefer_ffmpeg": True,
    }
    ffmpeg = _ffmpeg_dir()
    if ffmpeg:
        options["ffmpeg_location"] = ffmpeg
        # yt-dlp checks PATH (not ffmpeg_location) before allowing a partial
        # download, so make the local FFmpeg folder visible as well.
        path = os.environ.get("PATH", "")
        if ffmpeg.lower() not in path.lower():
            os.environ["PATH"] = ffmpeg + os.pathsep + path
    return options


def download(video_id: str, upload_id: str, on_progress=None, max_height: int = 1080) -> dict:
    """Download one YouTube video into the normal uploads folder.

    on_progress(fraction, detail) receives REAL byte progress from yt-dlp.
    max_height caps the source resolution (1080 = best available).
    Returns path/title/duration/uploader. Raises YouTubeFetchError on failure.
    """
    if not VIDEO_ID_RE.match(video_id or ""):
        raise YouTubeFetchError("That is not a valid YouTube video ID.")
    url = f"https://www.youtube.com/watch?v={video_id}"
    return _download_url(url, upload_id, on_progress, max_height)


def analysis_height(download_quality) -> int:
    """The copy used for speech analysis. The UI defaults to 480p (fast);

    selected clips are then re-downloaded at high quality before rendering.
    """
    try:
        quality = int(download_quality)
    except (TypeError, ValueError):
        quality = 480
    return quality if quality in (480, 720, 1080) else 480


def download_section(video_id: str, start: float, end: float, out_path, max_height: int = 1080,
                     on_progress=None) -> dict:
    """Download only one clip's time range at high quality (yt-dlp download-sections).

    Used when the analysis copy is low resolution: rendering then uses real high-quality
    pixels instead of upscaling. Raises YouTubeFetchError with a clear message.
    """
    if not VIDEO_ID_RE.match(video_id or ""):
        raise YouTubeFetchError("That is not a valid YouTube video ID.")
    if not is_available():
        raise YouTubeFetchError("YouTube downloading needs yt-dlp. Run: pip install yt-dlp")
    start, end = float(start), float(end)
    if end <= start:
        raise YouTubeFetchError("The selected clip has no duration.")
    import yt_dlp

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for old in out_path.parent.glob(out_path.stem + ".*"):
        try:
            old.unlink()
        except OSError:
            pass

    options = _base_options(out_path.stem, max_height)
    options["outtmpl"] = str(out_path.parent / (out_path.stem + ".%(ext)s"))
    options["download_ranges"] = lambda info, ydl: [{"start_time": start, "end_time": end}]
    options["force_keyframes_at_cuts"] = True
    options["overwrites"] = True

    def hook(data):
        if not on_progress:
            return
        try:
            if data.get("status") == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                done = float(data.get("downloaded_bytes") or 0)
                if total:
                    on_progress(min(0.99, done / float(total)),
                                f"high-quality section {int(min(0.99, done / float(total)) * 100)}%")
        except Exception as exc:
            raise Cancelled() from exc

    options["progress_hooks"] = [hook]
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    except Cancelled:
        raise
    except Exception as exc:
        if _caused_by_cancel(exc):
            raise Cancelled() from exc
        raise YouTubeFetchError(_friendly_error(exc))

    found = [p for p in out_path.parent.glob(out_path.stem + ".*")
             if p.is_file() and p.suffix.lower() in config.ALLOWED_EXTENSIONS]
    if not found:
        raise YouTubeFetchError("YouTube did not return the selected clip section.")
    found.sort(key=lambda p: (p.suffix.lower() != ".mp4", -p.stat().st_size))
    final = found[0]
    if final != out_path:
        try:
            final.replace(out_path)
        except OSError:
            out_path = final
    if not Path(out_path).is_file() or Path(out_path).stat().st_size < 1024:
        raise YouTubeFetchError("The high-quality clip section came back empty.")
    return {"path": Path(out_path), "start": start, "end": end}


def _download_url(url: str, upload_id: str, on_progress=None, max_height: int = 1080) -> dict:
    """Download any URL yt-dlp understands. Used by download() and tests."""
    if not is_available():
        raise YouTubeFetchError("YouTube downloading needs yt-dlp. Run: pip install yt-dlp")

    import yt_dlp

    base = _base_options(upload_id, max_height)

    try:
        with yt_dlp.YoutubeDL(base) as ydl:
            info = ydl.extract_info(url, download=False)
        _validate_info(info)
        expected = info.get("filesize") or info.get("filesize_approx")
        if expected:
            free = shutil.disk_usage(config.UPLOAD_DIR).free
            if free < expected * 2.5 + 500 * 1024 * 1024:
                raise YouTubeFetchError(
                    "Not enough free disk space for this download and its clips. "
                    "Free up some space or use the 'Delete my files' button in Settings.")

        # Work out the real total size of every stream yt-dlp selected, so the
        # bar keeps moving forward when the audio stream starts after the video.
        selected = info.get("requested_formats") or [info]
        sizes = {}
        for fmt in selected:
            fmt_id = str(fmt.get("format_id") or "")
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            if fmt_id and size:
                sizes[fmt_id] = float(size)
        total_expected = sum(sizes.values()) if len(sizes) == len(selected) else 0
        done_by_format = {}

        def hook(data):
            if not on_progress:
                return
            try:
                status = data.get("status")
                info_now = data.get("info_dict") or {}
                fmt_id = str(info_now.get("format_id") or "")
                if status == "downloading":
                    downloaded = float(data.get("downloaded_bytes") or 0)
                    if fmt_id:
                        done_by_format[fmt_id] = downloaded
                    stream_total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                    stream_fraction = (downloaded / stream_total) if stream_total else None
                    if total_expected and fmt_id:
                        done = sum(min(done_by_format.get(fid, 0), size) for fid, size in sizes.items())
                        fraction = max(0.0, min(0.99, done / total_expected))
                        label = _stream_label(data)
                        stream_part = (f"{label} {int(stream_fraction * 100)}% · "
                                       if stream_fraction is not None else "")
                        on_progress(fraction, f"{stream_part}total {int(fraction * 100)}% "
                                              f"of {_human_size(total_expected)}")
                    elif stream_fraction is not None:
                        fraction = max(0.0, min(0.99, stream_fraction))
                        on_progress(fraction, f"{_stream_label(data)}: {int(fraction * 100)}% "
                                              f"of {_human_size(stream_total)}")
                    else:
                        # Keep the same value but still let the Cancel button stop the download.
                        on_progress(0.0, f"{_stream_label(data)}: {_human_size(downloaded)} downloaded")
                elif status == "finished":
                    if fmt_id:
                        done_by_format[fmt_id] = float(data.get("downloaded_bytes") or 0)
                    if total_expected and fmt_id:
                        done = sum(min(done_by_format.get(fid, 0), size) for fid, size in sizes.items())
                        fraction = max(0.0, min(0.99, done / total_expected))
                        if fraction < 0.98:
                            on_progress(fraction, f"{_stream_label(data)} finished · "
                                                  f"total {int(fraction * 100)}%")
                        else:
                            on_progress(0.99, "downloaded; merging audio and video")
                    else:
                        on_progress(0.99, "downloaded; merging audio and video")
            except Exception as exc:
                # Keep the UI's Cancel button working even inside yt-dlp's hook.
                raise Cancelled() from exc

        options = dict(base)
        options["progress_hooks"] = [hook]
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True) or info
    except Cancelled:
        cleanup(upload_id)
        raise
    except YouTubeFetchError:
        cleanup(upload_id)
        raise
    except Exception as exc:
        cleanup(upload_id)
        if _caused_by_cancel(exc):
            raise Cancelled() from exc
        raise YouTubeFetchError(_friendly_error(exc))

    path = _find_output(upload_id)
    size = path.stat().st_size
    if size > config.MAX_UPLOAD_BYTES:
        cleanup(upload_id)
        raise YouTubeFetchError(
            f"This video is {_human_size(size)}, larger than the {config.MAX_UPLOAD_MB} MB limit. "
            "Upload a smaller version or raise MAX_UPLOAD_MB in config.py.")
    return {
        "path": path,
        "title": (info.get("title") or "").strip(),
        "duration": info.get("duration"),
        "uploader": (info.get("uploader") or info.get("channel") or "").strip(),
        "webpage_url": info.get("webpage_url") or url,
    }
