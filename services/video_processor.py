"""FFmpeg / FFprobe helpers: find the tools, read video info, extract audio."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import config

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class FFmpegMissingError(RuntimeError):
    """FFmpeg or FFprobe could not be found on this computer."""


class VideoInvalidError(ValueError):
    """The file is not a usable video (corrupted, no video stream, wrong length...)."""


class ProcessingError(RuntimeError):
    """FFmpeg started but failed while processing."""


# ---------------------------------------------------------------- finding tools
def _find_tool(name: str):
    exe = name + (".exe" if os.name == "nt" else "")
    folders = []
    if config.FFMPEG_DIR:
        folders.append(Path(config.FFMPEG_DIR))
    folders.extend(config.LOCAL_FFMPEG_DIRS)
    for folder in folders:
        candidate = folder / exe
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def check_ffmpeg() -> dict:
    """Report whether FFmpeg/FFprobe are usable (used by the homepage banner)."""
    ffmpeg, ffprobe = _find_tool("ffmpeg"), _find_tool("ffprobe")
    info = {"ok": False, "ffmpeg_path": ffmpeg, "ffprobe_path": ffprobe, "version": None, "error": None}
    if not ffmpeg or not ffprobe:
        missing = " and ".join(n for n, p in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not p)
        info["error"] = (f"FFmpeg is not installed ({missing} not found). "
                         "See the README for the 2-minute Windows setup.")
        return info
    try:
        out = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True,
                             timeout=10, creationflags=_NO_WINDOW)
        info["version"] = (out.stdout.splitlines() or ["unknown"])[0]
        info["ok"] = out.returncode == 0
        if not info["ok"]:
            info["error"] = "FFmpeg was found but could not run."
    except Exception as exc:
        info["error"] = f"FFmpeg was found but could not run: {exc}"
    return info


def _require_tools():
    status = check_ffmpeg()
    if not status["ok"]:
        raise FFmpegMissingError(status["error"])
    return status["ffmpeg_path"], status["ffprobe_path"]


# ---------------------------------------------------------------- hardware encoding
_ENCODER = None
_ENCODER_CHECKED = False
_ENCODER_CHOICES = ("h264_nvenc", "h264_qsv", "h264_amf", "h264_videotoolbox")


def _encoder_works(ffmpeg: str, name: str) -> bool:
    """Run a tiny test encode. Being listed by FFmpeg does not mean the GPU can use it."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-f", "lavfi", "-i", "color=c=black:s=128x72:d=0.1", "-frames:v", "1",
           "-c:v", name, "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                              creationflags=_NO_WINDOW)
        return proc.returncode == 0
    except Exception:
        return False


def pick_video_encoder() -> str:
    """Pick a hardware H.264 encoder when it truly works, otherwise libx264."""
    global _ENCODER, _ENCODER_CHECKED
    if _ENCODER_CHECKED:
        return _ENCODER
    _ENCODER_CHECKED = True
    setting = str(config.HARDWARE_ENCODING or "auto").strip().lower()
    if setting in ("off", "none", "software", "0", "false"):
        _ENCODER = "libx264"
        return _ENCODER
    choices = _ENCODER_CHOICES if setting in ("", "auto", "on", "1", "true") else (setting,)
    try:
        ffmpeg, _ = _require_tools()
    except FFmpegMissingError:
        _ENCODER = "libx264"
        return _ENCODER
    for name in choices:
        if _encoder_works(ffmpeg, name):
            print(f"[render] using hardware encoder {name}")
            _ENCODER = name
            return _ENCODER
    _ENCODER = "libx264"
    return _ENCODER


# ---------------------------------------------------------------- reading video info
def _parse_fps(rate: str) -> float:
    try:
        num, den = rate.split("/")
        return round(float(num) / float(den), 2) if float(den) else 0.0
    except (ValueError, AttributeError):
        return 0.0


def probe_video(path, validate=True) -> dict:
    """Return metadata for a video file, or raise VideoInvalidError.

    validate=False skips the user-facing length limits; used for internal
    temporary files such as one high-quality YouTube section.
    """
    _, ffprobe = _require_tools()
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=60, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise VideoInvalidError("Reading the video took too long. The file may be corrupted.")
    if proc.returncode != 0:
        raise VideoInvalidError("This file could not be read as a video. It may be corrupted or not a real video.")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise VideoInvalidError("FFprobe returned unreadable information for this file.")

    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and s.get("disposition", {}).get("attached_pic", 0) == 0), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise VideoInvalidError("No video track found in this file.")

    fmt = data.get("format", {})
    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0)
    except ValueError:
        duration = 0.0
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    rotation = 0                       # phone videos are often stored sideways with a rotation flag
    try:
        rotation = int(round(float((video.get("tags") or {}).get("rotate", 0))))
        for side in video.get("side_data_list") or []:
            if "rotation" in side:
                rotation = int(round(float(side["rotation"])))
    except (TypeError, ValueError):
        rotation = 0
    if abs(rotation) % 180 == 90:      # FFmpeg auto-rotates, so the picture we see is swapped
        width, height = height, width
    if width <= 0 or height <= 0:
        raise VideoInvalidError("The video has invalid dimensions.")
    if validate and duration < config.MIN_VIDEO_SECONDS:
        raise VideoInvalidError(f"The video is too short ({duration:.1f}s). Minimum is {config.MIN_VIDEO_SECONDS} seconds.")
    if validate and duration > config.MAX_VIDEO_HOURS * 3600:
        raise VideoInvalidError(f"The video is too long. Maximum is {config.MAX_VIDEO_HOURS} hours.")

    return {
        "duration": round(duration, 2),
        "width": width, "height": height,
        "fps": _parse_fps(video.get("avg_frame_rate", "")),
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name") if audio else None,
        "has_audio": audio is not None,
        "size_bytes": int(fmt.get("size") or 0),
        "rotation": rotation,
        "orientation": "vertical" if height > width else "landscape" if width > height else "square",
    }


# ---------------------------------------------------------------- audio extraction
def extract_audio(video_path, wav_path, duration: float, on_progress=None) -> Path:
    """Extract mono 16 kHz WAV (the format speech-to-text needs).

    on_progress(fraction 0..1) is called with REAL progress read from FFmpeg.
    """
    ffmpeg, _ = _require_tools()
    wav_path = Path(wav_path)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
           "-progress", "pipe:1", "-nostats", str(wav_path)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, creationflags=_NO_WINDOW)
    errors = []
    progress_keys = {"frame", "fps", "stream_0_0_q", "bitrate", "total_size", "out_time", "out_time_ms",
                     "out_time_us", "dup_frames", "drop_frames", "speed", "progress"}
    try:
        for line in proc.stdout:
            line = line.strip()
            key, _, value = line.partition("=")
            if key == "out_time_us" and on_progress and duration > 0:
                try:
                    on_progress(min(1.0, max(0.0, int(value) / 1_000_000 / duration)))
                except ValueError:
                    pass
            elif key not in progress_keys and line:
                errors.append(line)
        proc.wait()
    except Exception:
        proc.kill()
        try:
            proc.wait(timeout=5)        # make sure FFmpeg is gone and has released the output file
        except Exception:
            pass
        raise
    if proc.returncode != 0 or not wav_path.exists():
        wav_path.unlink(missing_ok=True)
        detail = " ".join(errors[-3:]) or "unknown error"
        raise ProcessingError(f"Audio extraction failed: {detail}")
    if on_progress:
        on_progress(1.0)
    return wav_path


# ---------------------------------------------------------------- generic runner (Phase 4)
def run_ffmpeg(args: list, duration: float, on_progress=None, cwd=None):
    """Run FFmpeg with the given arguments and report REAL progress (0..1) of `duration` seconds."""
    ffmpeg, _ = _require_tools()
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + args[:-1] + \
          ["-progress", "pipe:1", "-nostats", args[-1]]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            cwd=cwd, creationflags=_NO_WINDOW)
    progress_keys = {"frame", "fps", "stream_0_0_q", "stream_0_1_q", "bitrate", "total_size", "out_time",
                     "out_time_ms", "out_time_us", "dup_frames", "drop_frames", "speed", "progress"}
    errors = []
    try:
        for line in proc.stdout:
            line = line.strip()
            key, _, value = line.partition("=")
            if key == "out_time_us" and on_progress and duration > 0:
                try:
                    on_progress(min(1.0, max(0.0, int(value) / 1_000_000 / duration)))
                except ValueError:
                    pass
            elif key not in progress_keys and line:
                errors.append(line)
        proc.wait()
    except Exception:
        proc.kill()
        try:
            proc.wait(timeout=5)        # make sure FFmpeg is gone and has released the output file
        except Exception:
            pass
        raise
    if proc.returncode != 0:
        detail = " ".join(errors[-3:]) or "unknown error"
        if "No such filter" in detail and "ass" in detail:
            detail += (" -- Your FFmpeg build has no subtitle support. Use the 'release essentials' build "
                       "from gyan.dev (see README).")
        raise ProcessingError(detail)
    if on_progress:
        on_progress(1.0)
