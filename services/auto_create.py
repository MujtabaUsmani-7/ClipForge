"""Auto Create: one click turns a selected source and local upload into a captioned commentary clip.

Pipeline steps (each can be retried on its own, without repeating finished steps):

1. analyse  - transcribe the video's speech and sample/observe key frames in a 20-40s window.
2. script   - three grounded hooks and a 20-40 second commentary script, using only the
              transcript and frame observations (AI when configured, otherwise a local
              template that quotes the transcript and reports observed frame facts).
3. voice    - AI text-to-speech (Windows speech voices) or the user's own recording.
4. render   - mix the voice over the clip with the original audio lowered and burn in
              word-timed captions.
5. metadata - title, description, CC BY credit with the source link, and disclaimer.

The review screen lets the user edit the script, add an opinion, regenerate the voice and
preview, and change title/description. Publishing requires an explicit Approve first.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import config
from services import ai_clips, attribution, commentary, views_engine
from services.clip_generator import render_clip
from services.transcription import build_sentences, transcribe
from services.video_processor import (FFmpegMissingError, _NO_WINDOW, _require_tools, extract_audio,
                                      probe_video)

STEPS = [
    ("analyse", "Transcribe audio & sample key frames"),
    ("script", "Write 3 hooks & a commentary script"),
    ("voice", "Create the voiceover (AI or your own)"),
    ("render", "Mix voice over clip with word-timed captions"),
    ("metadata", "Write title, description & CC BY credit"),
]
STEP_ORDER = [s[0] for s in STEPS]
STEP_LABELS = dict(STEPS)
SESSION_RE = re.compile(r"^[0-9a-f]{32}$")
ID_RE = re.compile(r"^[0-9a-f]{32}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{11,32}$")
FRAME_RE = re.compile(r"^frame_\d{2}\.jpg$")
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
ALLOWED_RECORDING_EXT = {".webm", ".mp4", ".m4a", ".ogg", ".wav"}
MAX_RECORDING_BYTES = 200 * 1024 * 1024
MAX_SCRIPT_CHARS = 5000
MAX_OPINION_CHARS = 600
TTS_SILENCE = 0.18
WORDS_PER_SECOND = 2.5            # ~150 words per minute for duration estimates

_LOCK = threading.RLock()
_ACTIVE = set()


class AutoCreateError(ValueError):
    """A clear message that can be shown in the Auto Create panel."""


# ------------------------------------------------------------------ storage helpers
def _root() -> Path:
    return config.VIEWS_DIR / "autocreate"


def _session_dir(sid: str) -> Path:
    if not SESSION_RE.match(sid or ""):
        raise AutoCreateError("That Auto Create session is not valid.")
    return _root() / sid


def _read(sid: str):
    if not SESSION_RE.match(sid or ""):
        return None
    try:
        data = json.loads((_session_dir(sid) / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("id") == sid else None


def _write(session: dict):
    folder = _session_dir(session["id"])
    folder.mkdir(parents=True, exist_ok=True)
    session["updated_at"] = time.time()
    path = folder / "session.json"
    tmp = folder / ("session.json." + uuid.uuid4().hex[:8] + ".tmp")
    text = json.dumps(session, ensure_ascii=False, indent=1)
    # On Windows a syncing tool (OneDrive, antivirus) can briefly lock the target,
    # so retry the atomic swap and fall back to a direct write rather than losing a step update.
    for attempt in range(5):
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError:
            if attempt == 4:
                try:
                    path.write_text(text, encoding="utf-8")
                finally:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
            else:
                time.sleep(0.06 * (attempt + 1))


def _load(sid: str) -> dict:
    with _LOCK:
        session = _read(sid)
    if session is None:
        raise AutoCreateError("That Auto Create session was not found. Start Auto Create again.")
    return session


def _mutate(sid: str, fn):
    with _LOCK:
        session = _load(sid)
        result = fn(session)
        _write(session)
        return result


def _set_step(sid: str, key: str, **fields):
    def apply(s):
        st = s.setdefault("steps", {}).setdefault(key, {})
        st.update(fields)
    try:
        _mutate(sid, apply)
    except AutoCreateError:
        pass


def _update_session(sid: str, **fields):
    def apply(s):
        s.update(fields)
    return _mutate(sid, apply)


def _now() -> float:
    return time.time()


def _clean(text, limit=300) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _words(text: str) -> list:
    return re.findall(r"\S+", str(text or ""))


def _word_count(text: str) -> int:
    return len(_words(text))


def _estimate_seconds(text: str) -> float:
    return round(_word_count(text) / WORDS_PER_SECOND, 1)


def _find_upload(upload_id: str):
    if not ID_RE.match(upload_id or ""):
        return None
    for f in config.UPLOAD_DIR.glob(upload_id + ".*"):
        if f.is_file() and f.suffix.lower() in config.ALLOWED_EXTENSIONS:
            return f
    return None


def _upload_meta(upload_id: str) -> dict:
    if not ID_RE.match(upload_id or ""):
        return {}
    try:
        data = json.loads((config.UPLOAD_DIR / f"{upload_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ffprobe(path) -> dict:
    _, ffprobe = _require_tools()
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        raise AutoCreateError("That media file could not be read.")
    try:
        info = json.loads(proc.stdout or "{}")
    except ValueError:
        info = {}
    streams = info.get("streams") or []
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"duration": round(duration, 2),
            "has_audio": any(s.get("codec_type") == "audio" for s in streams),
            "has_video": any(s.get("codec_type") == "video" for s in streams)}


# ------------------------------------------------------------------ transcripts & frames
def _choose_window(sentences: list, duration: float):
    """Pick a complete-sentence 20-40s window with plenty of speech."""
    clean = []
    for s in sentences:
        try:
            start, end = float(s.get("start")), float(s.get("end"))
        except (TypeError, ValueError):
            continue
        text = _clean(s.get("text"), 500)
        if end <= start or not text:
            continue
        clean.append({"start": round(max(0.0, start), 2), "end": round(min(float(duration), end), 2),
                      "text": text})
    clean.sort(key=lambda s: s["start"])
    if not clean:
        raise AutoCreateError("No speech could be transcribed from this video, so a commentary script cannot be grounded.")
    if duration <= 40:
        return 0.0, round(min(float(duration), 40.0), 2), clean
    best = None
    for i, first in enumerate(clean):
        start = first["start"]
        if start > duration - 12:
            break
        chosen = []
        limit = min(duration, start + 40.0)
        for s in clean[i:]:
            if s["end"] <= limit + 0.05:
                chosen.append(s)
            else:
                break
        if not chosen:
            continue
        end = chosen[-1]["end"]
        length = end - start
        if length < 15:
            continue
        words = sum(_word_count(s["text"]) for s in chosen)
        score = words + (18 if 22 <= length <= 38 else 0) + (8 if 24 <= length <= 36 else 0)
        if length > 40:
            score -= 50
        if best is None or score > best[0]:
            best = (score, start, end, chosen)
    if best is None:
        start = 0.0
        end = min(float(duration), 32.0)
        chosen = [s for s in clean if s["start"] < end and s["end"] > start]
        if not chosen:
            chosen = clean[:1]
        return round(start, 2), round(end, 2), chosen
    return round(best[1], 2), round(best[2], 2), best[3]


def _extract_frames(video: Path, sid: str, start: float, end: float, on_progress=None) -> list:
    try:
        ffmpeg, _ = _require_tools()
    except FFmpegMissingError as exc:
        raise AutoCreateError(str(exc))
    folder = _session_dir(sid) / "frames"
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True, exist_ok=True)
    span = max(0.1, end - start)
    count = min(8, max(3, int(round(span / 4.0))))
    times = [start + span * ((i + 0.5) / count) for i in range(count)]
    frames = []
    for i, t in enumerate(times):
        name = f"frame_{i + 1:02d}.jpg"
        out = folder / name
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                "-vf", "scale=480:-2", "-q:v", "3", str(out)]
        try:
            proc = subprocess.run(args, capture_output=True, timeout=45, creationflags=_NO_WINDOW)
        except Exception as exc:
            raise AutoCreateError(f"Could not sample a key frame: {exc}")
        if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            out.unlink(missing_ok=True)
            continue
        frames.append({"name": name, "t": round(t, 2)})
        if on_progress:
            on_progress((i + 1) / max(1, count))
    if not frames:
        raise AutoCreateError("Could not sample any frames from this video. Check that the file is a playable video.")
    return [_observe_frame(sid, f) for f in frames]


def _observe_frame(sid: str, frame: dict) -> dict:
    """Conservative computer-vision facts about one sampled frame (no invented scene details)."""
    path = _session_dir(sid) / "frames" / frame["name"]
    faces = 0
    brightness = 0.0
    tone = "neutral"
    try:
        import cv2
        img = cv2.imread(str(path))
        if img is not None:
            h, w = img.shape[:2]
            if w > 480:
                img = cv2.resize(img, (480, max(2, int(h * 480 / w))))
            brightness = float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean())
            b, g, r = [float(x) for x in cv2.mean(img)[:3]]
            if max(r, g, b) - min(r, g, b) < 14:
                tone = "muted"
            elif r > b + 18:
                tone = "warm"
            elif b > r + 18:
                tone = "cool"
            else:
                tone = "neutral"
            try:
                from services.framing import get_finder
                found = get_finder().find(img, allow_person=False, thorough=False)
                faces = len(found or [])
            except Exception:
                faces = 0
    except Exception:
        pass
    bright_word = "dark" if brightness < 70 else ("bright" if brightness > 165 else "medium-bright")
    if faces <= 0:
        face_word = "no face detected"
    elif faces == 1:
        face_word = "one face"
    else:
        face_word = "two or more faces"
    return {"t": frame["t"], "file": frame["name"], "url": f"/media/auto/{sid}/frames/{frame['name']}",
            "faces": int(faces), "brightness": round(brightness, 1), "tone": tone,
            "description": f"{face_word}, {bright_word} frame, {tone} tones",
            "bright_word": bright_word}


def _frames_summary(frames: list) -> tuple:
    if not frames:
        return "No frames could be sampled.", "no frames sampled"
    n = len(frames)
    with_face = sum(1 for f in frames if f.get("faces", 0) > 0)
    bright = [f.get("bright_word") or "medium-bright" for f in frames]
    dark = sum(1 for b in bright if b == "dark")
    lit = sum(1 for b in bright if b == "bright")
    if dark >= n * 0.6:
        light = "mostly dark"
    elif lit >= n * 0.6:
        light = "mostly bright"
    else:
        light = "mixed brightness"
    tones = [f.get("tone") or "neutral" for f in frames]
    tone = max(sorted(set(tones)), key=tones.count)
    face_full = (f"a face is visible in {with_face} of {n} sampled frames" if with_face
                 else f"no face is detected in the {n} sampled frames")
    full = f"{face_full}; {light}, with {tone} tones."
    short = (f"face visible in {with_face}/{n} frames, {light}, {tone} tones" if with_face
             else f"no face in {n} frames, {light}, {tone} tones")
    return full, short


# ------------------------------------------------------------------ grounded script writing
STRUCTURES = [
    {"name": "Question → Quote → Frames → Analysis → Detail → Takeaway",
     "order": ["hook_question", "quote1", "frame", "analysis_a", "quote2", "takeaway_q"]},
    {"name": "Bold claim → Quote → Analysis → Frames → Detail → Takeaway",
     "order": ["hook_claim", "quote1", "analysis_b", "frame", "quote2", "takeaway_d"]},
    {"name": "Moment → Quote → Frames → Detail → Analysis → Call to action",
     "order": ["hook_watch", "quote1", "frame", "quote2", "analysis_c", "takeaway_cta"]},
    {"name": "Contrast → Quote → Analysis → Detail → Frames → Takeaway",
     "order": ["hook_question", "quote1", "analysis_a", "quote2", "frame", "takeaway_d"]},
]

_ANALYSIS = {
    "analysis_a": ("What makes it land is the restraint: the words stay simple while the picture carries the mood. "
                   "It never over-explains the moment."),
    "analysis_b": ("The interesting part is the pacing: a short line, a clear image, and no over-explaining. "
                   "That leaves room for the viewer to react instead of being told what to think."),
    "analysis_c": ("Notice how the clip lets the line and the picture do different jobs instead of spelling "
                   "everything out. That gap is where the tension sits."),
}
_TAKEAWAYS = {
    "takeaway_q": "My take: listen to what is said, then look at what is shown. What did you notice first?",
    "takeaway_d": "My takeaway is simple: the words set the tone, and the frame decides how it lands.",
    "takeaway_cta": ("For me, the line and the frame are doing two halves of the same job. "
                     "Follow for more breakdowns like this."),
}
_EXTRAS = [
    "It leaves room for the viewer to fill in the gaps instead of spelling everything out.",
    "That is why the moment sticks: nothing in it feels padded or over-produced.",
    "Watch it a second time and the same details stand out even more clearly.",
]


def _trim_quote(text: str, max_words: int = 12, ellipsis: bool = True) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip().strip('"“”')
    words = text.split()
    if len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(",.;:!?") + ("…" if ellipsis else ".")
    return text.strip()


def _pick_quotes(sentences: list) -> tuple:
    candidates = []
    for i, s in enumerate(sentences):
        text = _clean(s.get("text"), 400)
        n = _word_count(text)
        if n < 3:
            continue
        score = 0.0
        if 5 <= n <= 18:
            score += 3
        if 8 <= n <= 14:
            score += 1
        if "?" in text or "!" in text:
            score += 2
        if re.search(r"\d", text):
            score += 1
        if re.search(r"\b(but|because|never|always|why|how|really|actually|secret|mistake|wrong|changed)\b",
                     text, re.I):
            score += 1.5
        # The opening sentences are what viewers hear first, so prefer them for the quote the hooks are built on.
        if i <= max(1, len(sentences) // 3):
            score += 1.5
        candidates.append((score, i, text))
    if not candidates:
        raw = _clean(" ".join(str(s.get("text") or "") for s in sentences), 600)
        return (_trim_quote(raw, 12), "")
    candidates.sort(key=lambda x: (-x[0], x[1]))
    q1 = _trim_quote(candidates[0][2], 18, ellipsis=False)
    q2 = ""
    for _, _, text in candidates[1:]:
        candidate = _trim_quote(text, 14, ellipsis=False)
        if candidate and candidate.lower() != q1.lower():
            q2 = candidate
            break
    return q1, q2


def _safe_subject(title: str) -> str:
    text = _clean(title, 80)
    text = re.sub(r"[#*_\"“”]", "", text).strip(" -—–:;,.")
    return text or "this clip"


def _local_hooks(q1: str, frame_note: str = "") -> list:
    short = _trim_quote(q1, 8)
    frame = _trim_quote(frame_note, 8)
    # Hooks must come from transcript/frames, never the raw title. Hide when there's no evidence.
    if not short and not frame:
        return []
    subject = short or frame
    hooks = [
        {"style": "question", "label": "Question", "seconds": 2,
         "text": f'What is really going on when "{subject}"?',
         "tip": "Say it in the first two seconds and put it on screen."},
        {"style": "claim", "label": "Bold claim", "seconds": 2,
         "text": f'"{subject}" matters more than it first seems.',
         "tip": "Deliver it flat and confident ? no long intro before it."},
        {"style": "watch", "label": "Watch the end", "seconds": 2,
         "text": f'Watch how "{subject}" plays out in this moment.',
         "tip": "Cut straight into the moment after this line."},
    ]
    if short and frame and short.lower() != frame.lower():
        hooks[2]["text"] = f'Watch how "{short}" lines up with what you see.'
    return hooks


def _local_script(structure_index: int, hooks: list, q1: str, q2: str, frame_short: str) -> str:
    structure = STRUCTURES[structure_index]
    has_hooks = isinstance(hooks, list) and len(hooks) >= 3
    blocks = {
        "hook_question": hooks[0]["text"] if has_hooks else "",
        "hook_claim": hooks[1]["text"] if has_hooks else "",
        "hook_watch": hooks[2]["text"] if has_hooks else "",
        "quote1": (f"The clip puts it plainly: “{q1}”" if q1
                   else "The clip makes its point quickly, without a long setup."),
        "frame": f"The visuals back that up: {frame_short}.",
        "quote2": (f"Then comes the detail: “{q2}”" if q2 else ""),
        **_ANALYSIS, **_TAKEAWAYS,
    }
    chosen = [blocks[key] for key in structure["order"] if blocks.get(key)]
    def count(parts):
        return sum(_word_count(p) for p in parts)
    # Keep the spoken script in the 20-40 second range (~50-99 words at 150 wpm).
    if count(chosen) > 96:
        for optional in ("quote2",):
            if optional in structure["order"]:
                chosen = [blocks[key] for key in structure["order"] if blocks.get(key) and key != optional]
                if count(chosen) <= 96:
                    break
    extra_i = 0
    while count(chosen) < 58 and extra_i < len(_EXTRAS):
        chosen.insert(max(1, len(chosen) - 1), _EXTRAS[extra_i])
        extra_i += 1
    text = " ".join(chosen)
    # Last-resort length guard (keeps the contract even with unusually long frame summaries).
    words = _words(text)
    if len(words) > 100:
        text = " ".join(words[:100]).rstrip(",;:") + "."
    return text


def _validate_script_payload(raw: dict, structure_name: str):
    if not isinstance(raw, dict):
        raise AutoCreateError("The AI answer was not a script object.")
    hooks_raw = raw.get("hooks")
    if hooks_raw is None:
        hooks_raw = []
    if not isinstance(hooks_raw, list) or len(hooks_raw) not in (0, 3):
        raise AutoCreateError("The AI answer did not include valid hooks.")
    hooks = []
    for i, h in enumerate(hooks_raw):
        if not isinstance(h, dict):
            raise AutoCreateError("An AI hook was malformed.")
        text = _clean(h.get("text"), 160)
        if not text:
            continue
        hooks.append({"style": str(h.get("style") or ["question", "claim", "watch"][i]),
                      "label": str(h.get("label") or ["Question", "Bold claim", "Watch the end"][i])[:40],
                      "seconds": 2, "text": text, "tip": _clean(h.get("tip"), 160) or "Say it in the first two seconds."})
    if 0 < len(hooks) < 3:
        hooks = []  # incomplete = hide rather than show broken hooks
    script = _clean(raw.get("script"), MAX_SCRIPT_CHARS)
    if _word_count(script) < 45:
        raise AutoCreateError("The AI script was too short for 20-40 seconds.")
    est = _estimate_seconds(script)
    if not 20 <= est <= 40:
        raise AutoCreateError("The AI script was outside the 20-40 second range.")
    payload = {"hooks": hooks, "script": script, "structure": _clean(raw.get("structure_used"), 120) or structure_name}
    return payload


def _ai_script(analysis: dict, structure: dict) -> dict:
    cfg = ai_clips.get_config()
    if not ai_clips.is_ready(cfg):
        raise AutoCreateError("AI is not configured.")
    transcript = "\n".join(f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in analysis["sentences"])
    frames = "\n".join(f"- {f['t']:.1f}s: {f['description']}" for f in analysis["frames"])
    system = (
        "You write short-form video commentary scripts. Ground every factual statement ONLY in the "
        "transcript and frame observations supplied. Never invent names, numbers, causes, events, "
        "products, quotes or backstory that are not in that material. You MAY add analysis, "
        "interpretation and an opinion about what is shown, but must not present new facts. "
        "Do not just describe the clip: explain what makes the moment work. Return ONLY valid JSON "
        "with keys hooks (an array of 0 or 3 objects: label, text, tip; each hook <= 14 words for the first "
        "two seconds), script (60-95 spoken words, about 25-38 seconds at 150 wpm) and "
        "structure_used. No markdown fences."
    )
    user = (
        f"Required structure: {structure['name']}\n\n"
        f"TRANSCRIPT (verbatim, within the selected window):\n{transcript}\n\n"
        f"FRAME OBSERVATIONS (computer-vision facts only):\n{frames}\n\n"
        "Write the hooks (or [] if not enough information) and the commentary script now. Never use the source title as a hook. The script must follow the required "
        "structure, include analysis/context (not just description), and stay strictly grounded."
    )
    reply = ai_clips._chat(cfg, system, user, timeout=120)
    raw = ai_clips._parse_json(reply)
    result = _validate_script_payload(raw, structure["name"])
    result["model"] = cfg.get("model") or ""
    result["provider"] = cfg.get("provider") or ""
    return result


# ------------------------------------------------------------------ text-to-speech
_VOICES_CACHE = {"at": 0.0, "voices": []}
_VOICES_LOCK = threading.Lock()


def _powershell() -> str:
    if os.name != "nt":
        raise AutoCreateError("AI text-to-speech uses the built-in Windows speech voices. "
                              "On this computer, record your own voice instead.")
    return shutil.which("powershell") or shutil.which("pwsh") or "powershell"


def _tts_config() -> dict:
    provider = str(os.environ.get("CLIPFORGE_TTS_PROVIDER") or "auto").strip().lower()
    base = str(os.environ.get("CLIPFORGE_TTS_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "").strip().rstrip("/")
    key = str(os.environ.get("CLIPFORGE_TTS_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    model = str(os.environ.get("CLIPFORGE_TTS_MODEL") or "gpt-4o-mini-tts").strip() or "gpt-4o-mini-tts"
    voice = str(os.environ.get("CLIPFORGE_TTS_VOICE") or "alloy").strip() or "alloy"
    return {"provider": provider, "base_url": base, "api_key": key, "model": model, "voice": voice}


def _cloud_tts_ready(cfg=None) -> bool:
    cfg = cfg or _tts_config()
    if cfg["provider"] == "windows":
        return False
    if cfg["provider"] in ("off",):
        return False
    # "auto" or "openai" / "cloud": ready when base+key are present.
    return bool(cfg.get("base_url") and cfg.get("api_key"))


def _windows_tts_ready() -> bool:
    return os.name == "nt"


def list_tts_voices(force: bool = False) -> list:
    with _VOICES_LOCK:
        if not force and _VOICES_CACHE["voices"] and time.time() - _VOICES_CACHE["at"] < 300:
            return list(_VOICES_CACHE["voices"])
        voices = []
        cfg = _tts_config()
        if _cloud_tts_ready(cfg):
            # Common OpenAI-compatible voices; the configured default is first.
            names = []
            default_voice = cfg.get("voice") or "alloy"
            for v in [default_voice, "alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse"]:
                if v and v not in names:
                    names.append(v)
            for name in names:
                voices.append({"name": name, "gender": "Cloud", "culture": "multi", "provider": "cloud"})
        if _windows_tts_ready() and cfg.get("provider") != "cloud":
            script = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "try { $s.GetInstalledVoices() | ForEach-Object { $v=$_.VoiceInfo; "
                "Write-Output ($v.Name + '|' + $v.Gender + '|' + $v.Culture.Name) } } "
                "finally { $s.Dispose() }"
            )
            try:
                proc = subprocess.run([_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                       "-Command", script], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                                      creationflags=_NO_WINDOW)
            except Exception:
                proc = None
            if proc and proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    parts = [p.strip() for p in line.split("|")]
                    if len(parts) >= 3 and parts[0]:
                        voices.append({"name": parts[0], "gender": parts[1], "culture": parts[2], "provider": "windows"})
        _VOICES_CACHE.update({"at": time.time(), "voices": voices})
        return list(voices)


def tts_unavailable_message() -> str:
    """One clear message for every place that reports missing speech voices."""
    return ("No AI text-to-speech voices are available. Configure a cloud TTS provider "
            "(CLIPFORGE_TTS_BASE_URL/CLIPFORGE_TTS_API_KEY), or record your own voice instead.")


def _speech_chunks(text: str, max_chars: int = 220) -> list:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!?…])\s+", text)
    chunks, cur = [], ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(cur) + len(part) + 1 <= max_chars:
            cur = (cur + " " + part).strip()
        else:
            if cur:
                chunks.append(cur)
            while len(part) > max_chars:
                cut = part.rfind(" ", 0, max_chars)
                cut = cut if cut > 40 else max_chars
                chunks.append(part[:cut].strip())
                part = part[cut:].strip()
            cur = part
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()] or [text[:max_chars]]


def _timed_words(text: str, start: float, duration: float) -> list:
    tokens = _words(text)
    if not tokens:
        return []
    weights = []
    for token in tokens:
        clean = re.sub(r"[^\w'’]", "", token)
        weight = max(1, len(clean)) + (0.6 if token[-1:] in ".!?" else 0.0)
        weights.append(weight)
    total = sum(weights) or 1.0
    cur = start
    out = []
    for i, token in enumerate(tokens):
        span = max(0.06, duration * weights[i] / total)
        if i == len(tokens) - 1:
            span = max(0.06, start + duration - cur)
        out.append({"start": round(cur, 2), "end": round(cur + span, 2),
                    "word": (" " if i > 0 else "") + token})
        cur += span
    return out


def _synthesize_tts_cloud(text: str, voice_name: str, sid: str, on_progress=None) -> dict:
    """Synthesize speech via an OpenAI-compatible /audio/speech endpoint (works on any server OS)."""
    import urllib.request
    import urllib.error

    cfg = _tts_config()
    if not _cloud_tts_ready(cfg):
        raise AutoCreateError("Cloud TTS is not configured. Set CLIPFORGE_TTS_BASE_URL and CLIPFORGE_TTS_API_KEY, or use a Windows voice / record your own.")
    chunks = _speech_chunks(text, max_chars=600)
    if not chunks:
        raise AutoCreateError("Enter a commentary script before generating the voice.")
    folder = _session_dir(sid)
    work = folder / ("tts_" + uuid.uuid4().hex[:8])
    work.mkdir(parents=True, exist_ok=True)
    try:
        ffmpeg, _ = _require_tools()
        chunk_paths = []
        for i, chunk in enumerate(chunks):
            if on_progress:
                on_progress(0.05 + 0.6 * (i / max(1, len(chunks))))
            url = cfg["base_url"].rstrip("/") + "/audio/speech"
            body = json.dumps({
                "model": cfg.get("model") or "gpt-4o-mini-tts",
                "voice": voice_name or cfg.get("voice") or "alloy",
                "input": chunk,
                "format": "mp3",
            }).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("Authorization", f"Bearer {cfg['api_key']}")
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    audio = resp.read()
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                raise AutoCreateError(f"Cloud TTS failed ({exc.code}): {detail or exc.reason}")
            except Exception as exc:
                raise AutoCreateError(f"Cloud TTS request failed: {exc}")
            if not audio or len(audio) < 200:
                raise AutoCreateError("Cloud TTS returned no audio.")
            mp3 = work / f"chunk_{i:02d}.mp3"
            mp3.write_bytes(audio)
            wav = work / f"chunk_{i:02d}.wav"
            proc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(mp3),
                                   "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                                  creationflags=_NO_WINDOW)
            if proc.returncode != 0 or not wav.is_file():
                detail = (proc.stderr or "").strip().splitlines()
                raise AutoCreateError("Could not decode cloud TTS audio: " + (detail[-1] if detail else "ffmpeg error"))
            chunk_paths.append(wav)

        if on_progress:
            on_progress(0.75)
        durations = [_ffprobe(p)["duration"] for p in chunk_paths]
        words, cursor, planned = [], 0.0, 0.0
        for chunk, dur in zip(chunks, durations):
            dur = max(0.15, float(dur))
            words.extend(_timed_words(chunk, cursor, dur))
            cursor += dur + TTS_SILENCE
            planned += dur + TTS_SILENCE
        raw_out = folder / "voice.wav"
        inputs = []
        for p in chunk_paths:
            inputs += ["-i", str(p)]
        filters = [f"[{i}:a]aresample=48000,aformat=sample_fmts=s16:channel_layouts=mono,"
                   f"apad=pad_dur={TTS_SILENCE}[a{i}]" for i in range(len(chunk_paths))]
        filters.append("".join(f"[a{i}]" for i in range(len(chunk_paths)))
                       + f"concat=n={len(chunk_paths)}:v=0:a=1[aout]")
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + inputs + [
            "-filter_complex", ";".join(filters), "-map", "[aout]",
            "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(raw_out)]
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, creationflags=_NO_WINDOW)
        if proc.returncode != 0 or not raw_out.is_file() or raw_out.stat().st_size < 100:
            detail = (proc.stderr or "").strip().splitlines()
            raise AutoCreateError("Could not join the generated speech: " + (detail[-1] if detail else "ffmpeg error"))
        actual = _ffprobe(raw_out)["duration"]
        if actual > 0 and planned > 0:
            factor = actual / planned
            for w in words:
                w["start"] = round(max(0.0, min(actual, w["start"] * factor)), 2)
                w["end"] = round(max(w["start"] + 0.05, min(actual, w["end"] * factor)), 2)
        return {"path": raw_out, "duration": round(actual, 2), "words": words}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _synthesize_tts(text: str, voice_name: str, sid: str, on_progress=None) -> dict:
    """Synthesize speech and build word timings. Uses cloud TTS when configured, else Windows SAPI."""
    cfg = _tts_config()
    voices = list_tts_voices()
    chosen = next((v for v in voices if v.get("name") == voice_name), None)
    use_cloud = bool(chosen and chosen.get("provider") == "cloud")
    if not chosen and _cloud_tts_ready(cfg) and not _windows_tts_ready():
        use_cloud = True
    if use_cloud:
        return _synthesize_tts_cloud(text, voice_name, sid, on_progress=on_progress)
    if os.name != "nt":
        # No Windows SAPI on this OS - try cloud if possible.
        if _cloud_tts_ready(cfg):
            return _synthesize_tts_cloud(text, voice_name, sid, on_progress=on_progress)
        raise AutoCreateError("AI text-to-speech is not available on this server. Configure a cloud TTS provider (CLIPFORGE_TTS_BASE_URL/CLIPFORGE_TTS_API_KEY) or record your own voice.")
    chunks = _speech_chunks(text)
    if not chunks:
        raise AutoCreateError("Enter a commentary script before generating the voice.")
    folder = _session_dir(sid)
    work = folder / ("tts_" + uuid.uuid4().hex[:8])
    work.mkdir(parents=True, exist_ok=True)
    try:
        jobs = []
        for i, chunk in enumerate(chunks):
            jobs.append({"text": chunk, "voice": voice_name, "path": str(work / f"chunk_{i:02d}.wav")})
        jobs_file = work / "jobs.json"
        jobs_file.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
        ps1 = work / "speak.ps1"
        ps1.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "Add-Type -AssemblyName System.Speech\n"
            "$items = Get-Content -Raw -LiteralPath $args[0] -Encoding UTF8 | ConvertFrom-Json\n"
            "foreach ($it in @($items)) {\n"
            "  $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "  try {\n"
            "    $synth.SelectVoice([string]$it.voice)\n"
            "    $synth.Rate = 0\n"
            "    $synth.Volume = 100\n"
            "    $synth.SetOutputToWaveFile([string]$it.path)\n"
            "    $synth.Speak([string]$it.text)\n"
            "    $synth.SetOutputToNull()\n"
            "  } finally { $synth.Dispose() }\n"
            "}\n", encoding="utf-8")
        if on_progress:
            on_progress(0.05)
        try:
            proc = subprocess.run(
                [_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str(ps1), str(jobs_file)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=max(60, len(chunks) * 45 + 30),
                creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise AutoCreateError("The speech engine took too long. Try a shorter script or record your own voice.")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise AutoCreateError("AI text-to-speech failed: " + (detail[-1] if detail else "unknown speech engine error"))
        chunk_paths = [work / f"chunk_{i:02d}.wav" for i in range(len(chunks))]
        for p in chunk_paths:
            if not p.is_file() or p.stat().st_size < 100:
                raise AutoCreateError("AI text-to-speech did not produce audio. Check the selected voice and try again.")
        if on_progress:
            on_progress(0.45)
        durations = [_ffprobe(p)["duration"] for p in chunk_paths]
        words, cursor, planned = [], 0.0, 0.0
        for chunk, dur in zip(chunks, durations):
            dur = max(0.15, float(dur))
            words.extend(_timed_words(chunk, cursor, dur))
            cursor += dur + TTS_SILENCE
            planned += dur + TTS_SILENCE
        raw_out = folder / "voice.wav"
        ffmpeg, _ = _require_tools()
        inputs = []
        for p in chunk_paths:
            inputs += ["-i", str(p)]
        filters = [f"[{i}:a]aresample=48000,aformat=sample_fmts=s16:channel_layouts=mono,"
                   f"apad=pad_dur={TTS_SILENCE}[a{i}]" for i in range(len(chunk_paths))]
        filters.append("".join(f"[a{i}]" for i in range(len(chunk_paths)))
                       + f"concat=n={len(chunk_paths)}:v=0:a=1[aout]")
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + inputs + [
            "-filter_complex", ";".join(filters), "-map", "[aout]",
            "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(raw_out)]
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, creationflags=_NO_WINDOW)
        if proc.returncode != 0 or not raw_out.is_file() or raw_out.stat().st_size < 100:
            detail = (proc.stderr or "").strip().splitlines()
            raise AutoCreateError("Could not join the generated speech: " + (detail[-1] if detail else "ffmpeg error"))
        if on_progress:
            on_progress(0.75)
        actual = _ffprobe(raw_out)["duration"]
        if actual > 0 and planned > 0:
            factor = actual / planned
            for w in words:
                w["start"] = round(max(0.0, min(actual, w["start"] * factor)), 2)
                w["end"] = round(max(w["start"] + 0.05, min(actual, w["end"] * factor)), 2)
        return {"path": raw_out, "duration": round(actual, 2), "words": words}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _convert_m4a(src: Path, dest: Path):
    ffmpeg, _ = _require_tools()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(src),
         "-vn", "-c:a", "aac", "-b:a", "160k", str(dest)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, creationflags=_NO_WINDOW)
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size < 100:
        detail = (proc.stderr or "").strip().splitlines()
        raise AutoCreateError("Could not prepare the voiceover audio: " + (detail[-1] if detail else "ffmpeg error"))


def _extract_voice_wav(src: Path, dest_wav: Path, rate: int = 48000):
    ffmpeg, _ = _require_tools()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(src),
         "-vn", "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", str(dest_wav)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, creationflags=_NO_WINDOW)
    if proc.returncode != 0 or not dest_wav.is_file() or dest_wav.stat().st_size < 100:
        detail = (proc.stderr or "").strip().splitlines()
        raise AutoCreateError("Could not read the voiceover audio: " + (detail[-1] if detail else "ffmpeg error"))


def _fallback_voice_words(text: str, duration: float) -> list:
    words = _timed_words(text, 0.1, max(0.4, duration - 0.2))
    for w in words:
        w["start"] = round(min(duration, w["start"]), 2)
        w["end"] = round(min(duration, max(w["start"] + 0.05, w["end"])), 2)
    return words


# ------------------------------------------------------------------ step implementations
def _step_analyse(sid: str) -> str:
    session = _load(sid)
    upload_id = session["upload_id"]
    video = _find_upload(upload_id)
    if video is None:
        raise AutoCreateError("The uploaded video no longer exists. Upload it (or download the source) again.")
    meta = probe_video(video, validate=False)
    if meta["duration"] < 18:
        raise AutoCreateError("This video is too short for Auto Create. A 20-40 second commentary needs a source "
                              "of at least 18 seconds; pick a longer video.")
    if not meta.get("has_audio"):
        raise AutoCreateError("This video has no audio track, so there is no speech to transcribe. "
                              "Upload a video with speech or download the source with audio.")
    folder = _session_dir(sid)
    work = config.WORK_DIR / upload_id
    sentences, language, source = None, "", ""
    try:
        saved = json.loads((work / "analysis.json").read_text(encoding="utf-8"))
        if isinstance(saved.get("sentences"), list) and saved["sentences"]:
            sentences = saved["sentences"]
            language = str(saved.get("language") or "")
            source = "saved analysis"
    except (OSError, ValueError):
        pass
    if sentences is None:
        _set_step(sid, "analyse", progress=0.04, detail="Extracting audio…")
        wav = folder / "source_audio.wav"
        extract_audio(video, wav, meta["duration"],
                      on_progress=lambda f: _set_step(sid, "analyse", progress=0.05 + 0.30 * f,
                                                      detail=f"Extracting audio {int(f * 100)}%"))
        _set_step(sid, "analyse", progress=0.36, detail="Transcribing speech (Whisper)…")
        tr = transcribe(wav, meta["duration"],
                        on_progress=lambda f: _set_step(sid, "analyse", progress=0.36 + 0.38 * f,
                                                        detail=f"Transcribing speech {int(f * 100)}%"),
                        model_name=config.WHISPER_MODEL, language=None)
        sentences = build_sentences(tr.get("segments") or [])
        language = str(tr.get("language") or "")
        source = "Whisper " + str(tr.get("model") or config.WHISPER_MODEL)
        try:
            (folder / "source_transcript.json").write_text(json.dumps(tr, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        if not sentences:
            raise AutoCreateError("No speech could be transcribed from this video's audio. "
                                  "Auto Create needs spoken words in the transcript.")
    else:
        _set_step(sid, "analyse", progress=0.45, detail="Using the saved transcript…")
    start, end, window = _choose_window(sentences, meta["duration"])
    _set_step(sid, "analyse", progress=0.74, detail=f"Sampling key frames from {start:.1f}s–{end:.1f}s…")
    frames = _extract_frames(video, sid, start, end,
                             on_progress=lambda f: _set_step(sid, "analyse", progress=0.74 + 0.24 * f,
                                                            detail=f"Sampling & observing frames {int(f * 100)}%"))
    full, short = _frames_summary(frames)
    analysis = {
        "video": meta, "clip_start": start, "clip_end": end,
        "window_duration": round(end - start, 2), "language": language, "transcript_source": source,
        "sentences": window, "frames": frames, "frames_summary": full, "frames_short": short,
        "transcript_text": " ".join(s["text"] for s in window),
    }
    _update_session(sid, analysis=analysis)
    words = sum(_word_count(s["text"]) for s in window)
    _set_step(sid, "analyse", progress=1.0, detail=f"{words} words · {len(frames)} frames · {end - start:.0f}s window")
    return f"{words} words · {len(frames)} frames · {end - start:.0f}s window"


def _step_script(sid: str) -> str:
    session = _load(sid)
    analysis = session.get("analysis")
    if not analysis:
        raise AutoCreateError("The analysis step has not finished yet.")
    _set_step(sid, "script", progress=0.15, detail="Reading the transcript and frame observations…")
    seed = f"{session.get('key','')}|{session.get('source_title','')}|{analysis.get('transcript_text','')[:300]}"
    idx = hashlib.sha1(seed.encode("utf-8")).digest()[0] % len(STRUCTURES)
    structure = STRUCTURES[idx]
    q1, q2 = _pick_quotes(analysis.get("sentences") or [])
    local_hooks = _local_hooks(q1, analysis.get("frames_short") or "")
    local_text = _local_script(idx, local_hooks, q1, q2, analysis.get("frames_short") or "the sampled frames")
    hooks, text, source, note = local_hooks, local_text, "local", ""
    cfg = ai_clips.get_config()
    if ai_clips.is_ready(cfg):
        _set_step(sid, "script", progress=0.45, detail=f"Asking {cfg.get('model') or 'the AI'} for a grounded script…")
        try:
            ai = _ai_script(analysis, structure)
            hooks, text, source = ai["hooks"], ai["script"], "ai"
            structure = {**structure, "name": ai.get("structure") or structure["name"]}
            note = f"Written by {ai.get('provider') or cfg.get('provider')} · {ai.get('model') or cfg.get('model')} from the transcript and frame observations only."
        except Exception as exc:
            source = "local"
            note = f"AI script unavailable ({exc}); used the grounded local template instead."
    else:
        note = ("No AI provider is configured, so this is a template draft (not finished writing). "
                "Edit it in your own words or add your opinion before approving. "
                "Quotes come from the transcript; frame notes are computer-vision observations only.")
    wc = _word_count(text)
    est = _estimate_seconds(text)
    label = "template draft" if source == "local" else "AI draft"
    script = {"text": text, "word_count": wc, "est_seconds": est, "structure": structure["name"],
              "source": source, "label": label, "note": note, "updated_at": _now()}
    _update_session(sid, hooks=hooks, script=script)
    _set_step(sid, "script", progress=1.0, detail=f"{wc} words · about {est:.0f}s · {structure['name']} ({label})")
    return f"{wc} words · about {est:.0f}s · {structure['name']} ({label})"


def _step_voice(sid: str) -> str:
    session = _load(sid)
    req = session.get("voice_request") or {}
    mode = req.get("mode")
    folder = _session_dir(sid)
    script_text = str((session.get("script") or {}).get("text") or "").strip()
    if not script_text:
        raise AutoCreateError("Write or generate a commentary script before creating the voice.")
    if mode == "tts":
        voice_name = str(req.get("voice") or "").strip()
        voices = list_tts_voices()
        names = [v["name"] for v in voices]
        if not names:
            raise AutoCreateError(tts_unavailable_message())
        if not voice_name:
            voice_name = names[0]
        if voice_name not in names:
            raise AutoCreateError("That AI voice is not available. Pick one from the list.")
        _set_step(sid, "voice", progress=0.05, detail=f"Synthesising speech with {voice_name}…")
        result = _synthesize_tts(script_text, voice_name, sid,
                                 on_progress=lambda f: _set_step(sid, "voice", progress=0.05 + 0.78 * f,
                                                                 detail=f"Synthesising speech {int(f * 100)}%"))
        _set_step(sid, "voice", progress=0.88, detail="Storing the voiceover…")
        m4a = folder / "voice.m4a"
        _convert_m4a(result["path"], m4a)
        state = commentary.save_generated(session["key"], "voice", m4a, "audio/mp4")
        current = _load(sid)
        vpath = str(result["path"])
        chosen = next((v for v in voices if v.get("name") == voice_name), None)
        provider_note = "cloud text-to-speech" if (chosen and chosen.get("provider") == "cloud") else "the built-in Windows speech voice"
        voice = {"mode": "tts", "voice_name": voice_name, "source": "tts", "path": vpath,
                 "duration": result["duration"], "words": result["words"],
                 "word_count": len(result["words"]), "recording": state.get("active") or "",
                 "generated_at": _now(), "revision": current.get("revision", 0),
                 "note": f"AI text-to-speech using {provider_note}."}
        _update_session(sid, voice=voice)
        _set_step(sid, "voice", progress=1.0, detail=f"AI voice {result['duration']:.1f}s · {len(result['words'])} words timed")
        return f"AI voice {result['duration']:.1f}s · {len(result['words'])} words timed"
    if mode == "recorded":
        upload_name = str(session.get("recorded_upload") or "")
        src = (folder / upload_name) if upload_name else None
        if src is None or not src.is_file():
            raise AutoCreateError("No voiceover recording was received. Record your take in the panel, then try again.")
        info = _ffprobe(src)
        if not info["has_audio"]:
            raise AutoCreateError("The recording has no microphone audio. Check your microphone and record again.")
        if info["duration"] < 0.5:
            raise AutoCreateError("That recording is too short. Record at least a second.")
        if info["duration"] > 180:
            raise AutoCreateError("That recording is too long (maximum 3 minutes for Auto Create).")
        _set_step(sid, "voice", progress=0.1, detail="Reading your recording…")
        wav = folder / "voice.wav"
        _extract_voice_wav(src, wav, 48000)
        duration = _ffprobe(wav)["duration"] or info["duration"]
        words, align_note = [], ""
        try:
            wav16 = folder / "voice16.wav"
            _extract_voice_wav(src, wav16, 16000)
            _set_step(sid, "voice", progress=0.25, detail="Aligning captions to your voice…")
            tr = transcribe(wav16, duration,
                            on_progress=lambda f: _set_step(sid, "voice", progress=0.25 + 0.5 * f,
                                                            detail=f"Aligning captions {int(f * 100)}%"),
                            model_name=config.WHISPER_MODEL, language=None)
            for seg in tr.get("segments") or []:
                for w in seg.get("words") or []:
                    word = str(w.get("word") or "")
                    try:
                        ws, we = float(w.get("start")), float(w.get("end"))
                    except (TypeError, ValueError):
                        continue
                    if word.strip() and we > ws:
                        words.append({"start": round(max(0.0, ws), 2),
                                      "end": round(min(duration, we), 2), "word": word})
            wav16.unlink(missing_ok=True)
            if not words:
                align_note = "No words were recognised in the recording; captions follow the script timing."
        except Exception as exc:
            align_note = f"Speech alignment was unavailable ({exc}); captions follow the script timing."
        if not words:
            words = _fallback_voice_words(script_text, duration)
        _set_step(sid, "voice", progress=0.88, detail="Storing the voiceover…")
        m4a = folder / "voice.m4a"
        _convert_m4a(wav, m4a)
        state = commentary.save_generated(session["key"], "voice", m4a, "audio/mp4", generated=False)
        current = _load(sid)
        voice = {"mode": "recorded", "voice_name": "My recording", "source": "recorded", "path": str(wav),
                 "duration": round(duration, 2), "words": words, "word_count": len(words),
                 "recording": state.get("active") or "", "generated_at": _now(),
                 "revision": current.get("revision", 0),
                 "note": align_note or "Your own recording, with captions aligned to the spoken words."}
        _update_session(sid, voice=voice)
        _set_step(sid, "voice", progress=1.0, detail=f"Recorded voice {duration:.1f}s · {len(words)} words timed")
        return f"Recorded voice {duration:.1f}s · {len(words)} words timed"
    raise AutoCreateError("Choose AI text-to-speech or record your own voice first.")


def _step_render(sid: str) -> str:
    session = _load(sid)
    voice = session.get("voice") or {}
    if not voice.get("path"):
        raise AutoCreateError("Create the voiceover before rendering the preview.")
    folder = _session_dir(sid)
    voice_path = folder / str(voice["path"])
    if not voice_path.is_file():
        raise AutoCreateError("The voiceover audio is missing. Regenerate or re-record the voice.")
    if int(voice.get("revision", -1)) != int(session.get("revision", 0)):
        raise AutoCreateError("The script changed after the voice was created. Regenerate the voice first.")
    video = _find_upload(session["upload_id"])
    if video is None:
        raise AutoCreateError("The uploaded video no longer exists. Upload it again.")
    meta = probe_video(video, validate=False)
    voice_dur = float(voice.get("duration") or 0)
    if voice_dur <= 0:
        raise AutoCreateError("The voiceover has no usable duration.")
    needed = min(120.0, max(5.0, voice_dur + 0.35))
    start = float((session.get("analysis") or {}).get("clip_start") or 0.0)
    if meta["duration"] <= needed:
        start, end = 0.0, float(meta["duration"])
    else:
        start = max(0.0, min(start, float(meta["duration"]) - needed))
        end = min(float(meta["duration"]), start + needed)
    dur = end - start
    if dur <= 0:
        raise AutoCreateError("Could not choose a usable clip window.")
    words = voice.get("words") or []
    if not isinstance(words, list) or not words:
        words = _fallback_voice_words((session.get("script") or {}).get("text") or "", voice_dur)
    work = folder / "render_work"
    work.mkdir(parents=True, exist_ok=True)
    new_name = f"preview_{uuid.uuid4().hex[:8]}.mp4"
    new_path = folder / new_name
    final_path = folder / "preview.mp4"
    settings = {"quality": 720, "subtitles": True, "reframe": False, "sub_style": "bold",
                "pad_style": "blur", "audio_enhance": False, "camera_mode": "fixed", "pan_style": "natural"}
    clip = {"index": 1, "start": round(start, 2), "end": round(end, 2),
            "camera": {"mode": "fixed", "zoom": 1.0, "cx": 0.5, "cy": 0.5},
            "sub_style": "bold", "pad_style": "blur"}
    meta_info = session.get("metadata") or {}
    metadata = {"title": (meta_info.get("title") or session.get("source_title") or "Auto Create clip")[:120],
                "artist": session.get("creator") or "", "comment": "Auto Create commentary clip"}
    _set_step(sid, "render", progress=0.03, detail="Mixing the voiceover with lowered original audio…")
    try:
        info = render_clip(
            video, meta, clip, "vertical", settings, [], work, new_path, metadata,
            on_progress=lambda f: _set_step(sid, "render", progress=0.04 + 0.93 * f,
                                            detail=f"Rendering preview {int(f * 100)}%"),
            plan=None,
            commentary={"kind": "voice", "path": str(voice_path), "duck": 0.25},
            subtitle_words=words)
    except Exception as exc:
        new_path.unlink(missing_ok=True)
        raise AutoCreateError(f"Could not render the preview: {exc}")
    out_info = _ffprobe(new_path)
    if not out_info["has_audio"] or not out_info["has_video"] or out_info["duration"] < 1:
        new_path.unlink(missing_ok=True)
        raise AutoCreateError("The preview render produced an unusable file.")
    saved = False
    last_exc = None
    for attempt in range(5):
        try:
            os.replace(new_path, final_path)
            saved = True
            break
        except OSError as exc:
            last_exc = exc
            time.sleep(0.15 * (attempt + 1))
    if not saved:
        try:
            shutil.copyfile(new_path, final_path)
            new_path.unlink(missing_ok=True)
            saved = True
        except OSError as exc:
            last_exc = exc
    if not saved:
        new_path.unlink(missing_ok=True)
        raise AutoCreateError(f"Could not save the preview: {last_exc}")
    warning = ""
    if voice_dur > dur + 0.5:
        warning = (f"The source video is shorter than the voiceover ({dur:.1f}s available, {voice_dur:.1f}s of voice), "
                   "so the voice was trimmed to fit.")
    preview = {"filename": "preview.mp4", "start": round(start, 2), "end": round(end, 2),
               "duration": round(out_info["duration"], 2), "size_bytes": final_path.stat().st_size,
               "width": info.get("width"), "height": info.get("height"),
               "captions": int(info.get("subtitle_lines") or 0), "voice_mode": voice.get("mode"),
               "voice_name": voice.get("voice_name") or "", "rendered_at": _now(),
               "revision": int(session.get("revision", 0)), "warning": warning}
    current = _load(sid)
    _update_session(sid, preview=preview, approved=False, approved_at=0)
    detail = f"{preview['duration']:.1f}s · {preview['captions']} caption lines"
    _set_step(sid, "render", progress=1.0, detail=detail)
    return detail


def _valid_description(desc: str, creator: str, license_value: str):
    if not creator or creator.lower() not in desc.lower():
        return "The description must keep the creator credit."
    if "disclaimer" not in desc.lower():
        return "The description must keep the disclaimer text."
    if license_value == "creativeCommon":
        low = desc.lower()
        if "creative commons" not in low:
            return "The description must keep the Creative Commons credit wording."
        if "http://" not in low and "https://" not in low:
            return "The description must keep the link to the original video."
    return ""


def _make_title(hook_text: str, source_title: str) -> str:
    base = _clean(hook_text, 95) or _clean(source_title, 85) or "Auto Create clip"
    title = (base[:89].rstrip() + " #shorts") if len(base) <= 89 else base[:100].rstrip()
    if _norm(title) == _norm(source_title):
        title = ("Worth a closer look: " + base)[:95].rstrip() + " #shorts"
        title = title[:100]
    return title


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _default_attribution(session: dict) -> dict:
    return {"creator": session.get("creator") or "Original creator",
            "title": session.get("source_title") or "",
            "source_url": session.get("source_url") or "",
            "license": session.get("license") or ""}


def _step_metadata(sid: str) -> str:
    session = _load(sid)
    existing = session.get("metadata")
    if session.get("metadata_edited") and isinstance(existing, dict) and existing.get("title"):
        _set_step(sid, "metadata", progress=1.0, detail="Keeping your edited title and description")
        return "Keeping your edited title and description"
    _set_step(sid, "metadata", progress=0.3, detail="Writing title, description and credit…")
    hooks = session.get("hooks") or []
    hook_text = hooks[1]["text"] if len(hooks) > 1 else (hooks[0]["text"] if hooks else "")
    title = _make_title(hook_text, session.get("source_title") or "")
    creator = session.get("creator") or "Original creator"
    license_value = session.get("license") or ""
    source_url = session.get("source_url") or ""
    if license_value == "creativeCommon" and not source_url:
        raise AutoCreateError("A Creative Commons credit needs the original video link. "
                              "Pick the video from the CC results (which include its link) and try again.")
    attr = _default_attribution(session)
    default_desc = attribution.build_description(attr, start_seconds=None, hook="")
    try:
        description = attribution.build_description(
            attr, start_seconds=(session.get("analysis") or {}).get("clip_start"),
            hook=title.removesuffix(" #shorts").strip())
    except Exception:
        description = default_desc
    problem = _valid_description(description, creator, license_value)
    if problem:
        raise AutoCreateError(problem)
    credit = f"Credit: {creator}."
    if source_url:
        credit += f" {source_url}"
    if license_value == "creativeCommon":
        credit += " — Creative Commons Attribution (CC BY); the licence can change or be removed by the uploader."
    metadata = {"title": title[:100], "description": description[:4900], "credit": credit,
                "generated_title": title[:100], "generated_description": description[:4900],
                "default_title": session.get("source_title") or "", "auto_description": default_desc,
                "creator": creator, "source_url": source_url, "license": license_value,
                "generated_at": _now()}
    _update_session(sid, metadata=metadata)
    _set_step(sid, "metadata", progress=1.0, detail="Title, description, CC BY credit and disclaimer ready")
    return "Title, description, CC BY credit and disclaimer ready"


# ------------------------------------------------------------------ worker chain
def _run_chain(sid: str, from_step: str):
    if from_step not in STEP_ORDER:
        return
    for step in STEP_ORDER[STEP_ORDER.index(from_step):]:
        try:
            session = _load(sid)
        except AutoCreateError:
            return
        if step == "voice":
            req = session.get("voice_request") or {}
            mode = req.get("mode")
            if mode == "recorded" and not session.get("recorded_upload"):
                _set_step(sid, "voice", status="waiting", progress=0.0, error="",
                          detail="Record your voiceover take; it will be aligned and mixed automatically.")
                return
            if mode not in ("tts", "recorded"):
                _set_step(sid, "voice", status="waiting", progress=0.0, error="",
                          detail="Choose AI text-to-speech or record your own voice.")
                return
        _set_step(sid, step, status="running", progress=0.0, detail="Starting…", error="")
        try:
            if step == "analyse":
                detail = _step_analyse(sid)
            elif step == "script":
                detail = _step_script(sid)
            elif step == "voice":
                detail = _step_voice(sid)
            elif step == "render":
                detail = _step_render(sid)
            else:
                detail = _step_metadata(sid)
            _set_step(sid, step, status="done", progress=1.0, detail=detail or "Done", error="")
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            _set_step(sid, step, status="failed", error=message, detail="Failed — fix the issue, then press Retry.")
            return


def _spawn(sid: str, from_step: str) -> bool:
    with _LOCK:
        if sid in _ACTIVE:
            return False
        _ACTIVE.add(sid)

    def runner():
        try:
            _run_chain(sid, from_step)
        except Exception as exc:  # defensive: a crash in status updates must not hang _ACTIVE
            print(f"[auto-create {sid[:8]}] worker error: {exc}")
        finally:
            with _LOCK:
                _ACTIVE.discard(sid)

    threading.Thread(target=runner, daemon=True, name=f"auto-create-{sid[:8]}").start()
    return True


# ------------------------------------------------------------------ public session
def _step_list(session: dict) -> list:
    out = []
    for key, label in STEPS:
        st = (session.get("steps") or {}).get(key) or {}
        out.append({"key": key, "label": label, "status": st.get("status") or "pending",
                    "progress": float(st.get("progress") or 0.0), "detail": st.get("detail") or "",
                    "error": st.get("error") or ""})
    return out


def _voice_public(session: dict):
    voice = session.get("voice")
    if not isinstance(voice, dict) or not voice.get("path"):
        return None
    return {k: voice.get(k) for k in ("mode", "voice_name", "source", "duration", "word_count",
                                      "recording", "generated_at", "revision", "note")}


def _preview_public(session: dict):
    preview = session.get("preview")
    if not isinstance(preview, dict) or not preview.get("filename"):
        return None
    sid = session["id"]
    if not (_session_dir(sid) / preview["filename"]).is_file():
        return None
    stamp = int(float(preview.get("rendered_at") or 0) * 1000)
    return {"url": f"/media/auto/{sid}/preview?v={stamp}", "filename": preview["filename"],
            "start": preview.get("start"), "end": preview.get("end"), "duration": preview.get("duration"),
            "captions": preview.get("captions"), "voice_mode": preview.get("voice_mode"),
            "voice_name": preview.get("voice_name"), "rendered_at": preview.get("rendered_at"),
            "revision": preview.get("revision"), "warning": preview.get("warning") or ""}


def _can_approve(session: dict) -> bool:
    steps = session.get("steps") or {}
    if any((steps.get(k) or {}).get("status") != "done" for k in ("voice", "render", "metadata")):
        return False
    voice, preview = session.get("voice") or {}, session.get("preview") or {}
    rev = int(session.get("revision") or 0)
    if int(voice.get("revision", -1)) != rev or int(preview.get("revision", -1)) != rev:
        return False
    if not preview.get("filename") or not (_session_dir(session["id"]) / preview["filename"]).is_file():
        return False
    meta = session.get("metadata") or {}
    if not meta.get("title") or not meta.get("description"):
        return False
    return True


def _recover_stale(session: dict) -> dict:
    """Mark an interrupted 'running' step retryable after a server restart (read paths only)."""
    sid = session.get("id") or ""
    if sid in _ACTIVE:
        return session
    steps = session.get("steps") or {}
    if not any((s or {}).get("status") == "running" for s in steps.values()):
        return session

    def recover(s):
        if sid in _ACTIVE:
            return
        for s2 in (s.get("steps") or {}).values():
            if s2.get("status") == "running":
                s2.update({"status": "failed", "error": "The server stopped while this step was running. Press Retry.",
                           "detail": "Interrupted — press Retry."})

    try:
        return _mutate(sid, recover)
    except AutoCreateError:
        return session


def public_session(session: dict) -> dict:
    sid = session["id"]
    steps = _step_list(session)
    analysis = session.get("analysis") or {}
    preview = _preview_public(session)
    rev = int(session.get("revision") or 0)
    approved = bool(session.get("approved")) and int(session.get("approved_revision", -1)) == rev
    stale = bool(preview and int(preview.get("revision", -1)) != rev)
    return {
        "ok": True, "id": sid, "key": session.get("key"), "upload_id": session.get("upload_id"),
        "source_title": session.get("source_title") or "", "creator": session.get("creator") or "",
        "source_url": session.get("source_url") or "", "license": session.get("license") or "",
        "upload_name": session.get("upload_name") or "",
        "created_at": session.get("created_at"), "updated_at": session.get("updated_at"),
        "steps": steps, "running": sid in _ACTIVE,
        "hooks": session.get("hooks") or [],
        "script": session.get("script") or None,
        "analysis": {"clip_start": analysis.get("clip_start"), "clip_end": analysis.get("clip_end"),
                     "window_duration": analysis.get("window_duration"), "language": analysis.get("language"),
                     "transcript_source": analysis.get("transcript_source"),
                     "frames_summary": analysis.get("frames_summary") or "",
                     "frames": [{"url": f.get("url"), "t": f.get("t"), "description": f.get("description")}
                                for f in (analysis.get("frames") or [])]} if analysis else None,
        "voice": _voice_public(session), "preview": preview,
        "voice_request": session.get("voice_request") or {"mode": "", "voice": ""},
        "metadata": session.get("metadata") or None, "metadata_edited": bool(session.get("metadata_edited")),
        "revision": rev, "approved": approved, "approved_at": session.get("approved_at") or 0,
        "can_approve": _can_approve(session) and not approved, "preview_stale": stale,
        "published": session.get("published") or None,
        "contribution_ok": _contribution_ok(session),
        "ai_ready": bool(ai_clips.is_ready(ai_clips.get_config())),
    }


# ------------------------------------------------------------------ public operations
def create_session(data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    key = str(data.get("key") or "").strip()
    upload_id = str(data.get("upload_id") or "").strip()
    if not KEY_RE.match(key):
        raise AutoCreateError("Pick a Creative Commons video (or use your current source) first.")
    if not ID_RE.match(upload_id):
        raise AutoCreateError("Upload your video file (or download the selected source) before starting Auto Create.")
    video = _find_upload(upload_id)
    if video is None:
        raise AutoCreateError("Your uploaded video is no longer on this computer. Upload it again, then press Auto Create.")
    meta = _upload_meta(upload_id)
    title = _clean(data.get("title") or meta.get("title") or meta.get("original_name") or video.stem, 180)
    # Risk check: high-risk sources (cartoons, film/TV scenes, sports, music videos,
    # "full episode" titles, compilations) are blocked from Auto Create.
    risk = views_engine.classify_risk(title)
    if risk["label"] == "High risk":
        raise AutoCreateError("Auto Create is blocked for this source: " + risk["reason"] + ". Pick a different Creative Commons source.")
    creator = _clean(data.get("channel") or meta.get("creator") or "", 100) or "Original creator"
    url = _clean(data.get("url") or meta.get("source_url") or "", 300)
    if not url and YOUTUBE_ID_RE.match(key):
        url = f"https://www.youtube.com/watch?v={key}"
    license_value = "creativeCommon" if (data.get("license") == "creativeCommon" or meta.get("license") == "creativeCommon") else ""
    sid = uuid.uuid4().hex
    folder = _session_dir(sid)
    (folder / "frames").mkdir(parents=True, exist_ok=True)
    session = {
        "id": sid, "key": key, "upload_id": upload_id, "upload_name": _clean(meta.get("original_name") or video.name, 200),
        "source_title": title, "creator": creator, "source_url": url, "license": license_value,
        "created_at": _now(), "updated_at": _now(), "revision": 0, "approved": False, "approved_at": 0,
        "approved_revision": -1, "metadata_edited": False, "recorded_upload": "",
        "voice_request": {"mode": "", "voice": ""}, "voice": None, "preview": None, "metadata": None,
        "hooks": [], "script": None, "analysis": None,
        "steps": {k: {"status": "pending", "progress": 0.0, "detail": "", "error": ""} for k in STEP_ORDER},
    }
    with _LOCK:
        _prune_sessions()
        _write(session)
    _spawn(sid, "analyse")
    return public_session(_load(sid))


def get_session(sid: str) -> dict:
    session = _recover_stale(_load(sid))
    return public_session(session)


def latest_session(key: str, upload_id: str = "") -> dict | None:
    root = _root()
    if not root.is_dir():
        return None
    best = None
    try:
        folders = list(root.iterdir())
    except OSError:
        return None
    for folder in folders:
        if not folder.is_dir() or not SESSION_RE.match(folder.name):
            continue
        try:
            data = json.loads((folder / "session.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("key") != key:
            continue
        if upload_id and data.get("upload_id") != upload_id:
            continue
        if best is None or float(data.get("updated_at") or 0) > float(best.get("updated_at") or 0):
            best = data
    return public_session(_recover_stale(best)) if best else None


def retry_step(sid: str, step: str) -> dict:
    step = str(step or "")
    if step not in STEP_ORDER:
        raise AutoCreateError("Unknown Auto Create step.")
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("A step is still running. Wait for it to finish, then try again.")
        st = (session.get("steps") or {}).get(step) or {}
        if st.get("status") != "failed":
            raise AutoCreateError("Only a failed step can be retried. Use the generate/record buttons to redo other steps.")
        if step == "voice":
            req = session.get("voice_request") or {}
            if req.get("mode") == "recorded" and not session.get("recorded_upload"):
                raise AutoCreateError("Record your voiceover first, then press Retry.")
            if req.get("mode") not in ("tts", "recorded"):
                raise AutoCreateError("Choose AI text-to-speech or record your own voice first.")
    if not _spawn(sid, step):
        raise AutoCreateError("This Auto Create session is already running.")
    return get_session(sid)


def update_script(sid: str, data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("Wait for the current step to finish before editing the script.")
        script = session.get("script") or {}
        old = str(script.get("text") or "").strip()
        text = str(data.get("script") if data.get("script") is not None else old).strip()
        if not text:
            raise AutoCreateError("The commentary script cannot be empty.")
        if len(text) > MAX_SCRIPT_CHARS:
            raise AutoCreateError(f"The script is too long (maximum {MAX_SCRIPT_CHARS} characters).")
        opinion = str(data.get("opinion") or "").strip()
        opinion_added = False
        if opinion:
            if len(opinion) > MAX_OPINION_CHARS:
                raise AutoCreateError(f"Keep your added opinion under {MAX_OPINION_CHARS} characters.")
            if opinion.lower() not in text.lower():
                extra = opinion if opinion[-1:] in ".!?" else opinion + "."
                text = (text.rstrip() + " " + extra).strip()
                opinion_added = True
        if text != old:
            # Only a real change counts as the user's contribution; re-submitting
            # text (or an opinion already in the template) must not flip the gate.
            if opinion_added:
                session["opinion_text"] = opinion
            script.update({"text": text, "word_count": _word_count(text), "est_seconds": _estimate_seconds(text),
                           "updated_at": _now()})
            session["script"] = script
            session["script_edited"] = True
            session["revision"] = int(session.get("revision") or 0) + 1
            session["approved"] = False
            session["approved_at"] = 0
            steps = session.setdefault("steps", {})
            if (steps.get("voice") or {}).get("status") == "done":
                steps["voice"]["detail"] = "Script changed — regenerate the voice."
            if (steps.get("render") or {}).get("status") == "done":
                steps["render"]["detail"] = "Script changed — regenerate the preview."
            _write(session)
        return public_session(session)


def request_voice(sid: str, data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    mode = str(data.get("mode") or "").strip()
    if mode not in ("tts", "recorded"):
        raise AutoCreateError("Choose AI text-to-speech or record your own voice.")
    folder = _session_dir(sid)
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("Wait for the current step to finish before changing the voice.")
        script_text = str((session.get("script") or {}).get("text") or "").strip()
        if not script_text:
            raise AutoCreateError("Write or generate a commentary script before creating the voice.")
        steps = session.setdefault("steps", {})
        if mode == "tts":
            voices = list_tts_voices()
            names = [v["name"] for v in voices]
            if not names:
                raise AutoCreateError(tts_unavailable_message())
            voice_name = str(data.get("voice") or names[0]).strip()
            if voice_name not in names:
                raise AutoCreateError("That AI voice is not installed. Pick one from the list.")
            session["voice_request"] = {"mode": "tts", "voice": voice_name}
            session["revision"] = int(session.get("revision") or 0) + 1
            session["approved"] = False
            session["approved_at"] = 0
            steps.setdefault("voice", {}).update({"status": "pending", "progress": 0.0, "error": "",
                                                  "detail": "Waiting to generate the AI voice…"})
            _write(session)
        else:
            session["voice_request"] = {"mode": "recorded", "voice": ""}
            session["approved"] = False
            session["approved_at"] = 0
            steps.setdefault("voice", {}).update({"status": "waiting", "progress": 0.0, "error": "",
                                                  "detail": "Record your voiceover take; it will be aligned and mixed automatically."})
            _write(session)
            return public_session(session)
    if not _spawn(sid, "voice"):
        raise AutoCreateError("This Auto Create session is already running.")
    return get_session(sid)


def upload_recording(sid: str, file_storage) -> dict:
    """Save the user's own voiceover take for Auto Create (multipart upload)."""
    if file_storage is None or not getattr(file_storage, "filename", ""):
        raise AutoCreateError("No recording was received.")
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("Wait for the current step to finish before recording a new voiceover.")
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in ALLOWED_RECORDING_EXT:
        ext = ".webm"
    folder = _session_dir(sid)
    tmp = folder / ("recorded_tmp_" + uuid.uuid4().hex[:8] + ext)
    try:
        file_storage.save(tmp)
        size = tmp.stat().st_size
        if size <= 0:
            raise AutoCreateError("The recording is empty.")
        if size > MAX_RECORDING_BYTES:
            raise AutoCreateError("The recording is too large (maximum 200 MB).")
        info = _ffprobe(tmp)
        if not info["has_audio"]:
            raise AutoCreateError("The recording has no microphone audio. Check your microphone and record again.")
        final = folder / ("recorded_upload" + ext)
        old = folder / str(session.get("recorded_upload") or "")
        try:
            if old.name and old.name != final.name and old.is_file() and old.parent == folder:
                old.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            if final.exists():
                final.unlink(missing_ok=True)
        except OSError:
            pass
        tmp.replace(final)
    finally:
        tmp.unlink(missing_ok=True)
    with _LOCK:
        session = _load(sid)
        session["recorded_upload"] = final.name
        session["voice_request"] = {"mode": "recorded", "voice": ""}
        session["revision"] = int(session.get("revision") or 0) + 1
        session["approved"] = False
        session["approved_at"] = 0
        steps = session.setdefault("steps", {})
        steps.setdefault("voice", {}).update({"status": "pending", "progress": 0.0, "error": "",
                                              "detail": "Waiting to process your recording…"})
        _write(session)
    if not _spawn(sid, "voice"):
        raise AutoCreateError("This Auto Create session is already running.")
    return get_session(sid)


def update_metadata(sid: str, data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("Wait for the current step to finish before editing the title or description.")
        meta = session.get("metadata")
        if not isinstance(meta, dict) or not meta.get("title"):
            raise AutoCreateError("Wait for the metadata step to finish first.")
        title = _clean(data.get("title") if data.get("title") is not None else meta.get("title"), 100)
        description = str(data.get("description") if data.get("description") is not None else meta.get("description") or "").strip()
        if not title:
            raise AutoCreateError("The title cannot be empty.")
        if len(title) > 100:
            raise AutoCreateError("A YouTube title can be at most 100 characters.")
        if len(description) > 4900:
            raise AutoCreateError("The description is too long (YouTube allows about 5000 characters).")
        problem = _valid_description(description, session.get("creator") or "", session.get("license") or "")
        if problem:
            raise AutoCreateError(problem)
        if title != meta.get("title") or description != meta.get("description"):
            meta["title"] = title
            meta["description"] = description
            meta["edited_at"] = _now()
            session["metadata"] = meta
            session["metadata_edited"] = True
            session["approved"] = False
            session["approved_at"] = 0
            _write(session)
        return public_session(session)


def _contribution_ok(session: dict) -> bool:
    voice = session.get("voice") or {}
    own_voice = voice.get("mode") == "recorded"
    opinion = bool(str(session.get("opinion_text") or "").strip())
    edited = bool(session.get("script_edited"))
    return own_voice or opinion or edited


def _originality(session: dict) -> dict:
    meta = session.get("metadata") or {}
    voice = session.get("voice") or {}
    own_voice = voice.get("mode") == "recorded"
    opinion = str(session.get("opinion_text") or "").strip()
    script_edited = bool(session.get("script_edited"))
    has_own_text = bool(script_edited or opinion)
    # Only a real recorded voice counts as "your voice/face" for originality.
    # An AI TTS voiceover is not the user's own voice.
    commentary_info = commentary.active_for(session.get("upload_id") or "", {"source_video_id": session.get("key") or ""}) if own_voice else {}
    # Generated metadata is the baseline, not user text: only real edits by the
    # user (or a rewritten script / written opinion) earn originality points.
    generated_title = meta.get("generated_title") or meta.get("title") or ""
    generated_desc = meta.get("generated_description") or meta.get("description") or ""
    data = {
        "upload_id": session.get("upload_id") or "", "key": session.get("key") or "",
        "license": session.get("license") or "", "title": meta.get("title") or "",
        "default_title": generated_title,
        "description": meta.get("description") or "", "auto_description": generated_desc,
        "series_id": "",
        "camera": {"mode": "track", "zoom": 1.0, "cx": 0.5, "cy": 0.5},
        "extras": {"own_text": has_own_text, "rewritten_script": script_edited,
                   "own_edits": False, "series": False,
                   "comparison": bool(opinion), "comparison_note": opinion},
    }
    upload_meta = {"license": session.get("license") or "", "source_video_id": session.get("key") or ""}
    return views_engine.score_originality(session.get("upload_id") or "", data, upload_meta, commentary_info=commentary_info)


def approve(sid: str) -> dict:
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("Wait for the current step to finish before approving.")
        if not _can_approve(session):
            raise AutoCreateError("Create a current preview and metadata before approving. "
                                  "If you edited the script, regenerate the voice and preview first.")
        if not _contribution_ok(session):
            raise AutoCreateError("Before approving, add your own contribution: edit the script, add your own opinion, or record your own voice. Template text plus AI text-to-speech alone cannot be approved.")
        score = _originality(session)
        if score.get("required") and not score.get("pass"):
            raise AutoCreateError("Originality check: " + score.get("message", "score is below 50.") +
                                  " Add your own opinion, record your own voice, or make more of your own edits, then regenerate the voice and preview.")
        session["approved"] = True
        session["approved_at"] = _now()
        session["approved_revision"] = int(session.get("revision") or 0)
        _write(session)
        pub = public_session(session)
    pub["originality"] = score
    return pub


def prepare_publish(sid: str) -> dict:
    """Validate approval/credit and return what the app needs to copy and upload the preview."""
    with _LOCK:
        session = _load(sid)
        if sid in _ACTIVE:
            raise AutoCreateError("Wait for the current step to finish before publishing.")
        rev = int(session.get("revision") or 0)
        if not session.get("approved") or int(session.get("approved_revision", -1)) != rev:
            raise AutoCreateError("Press Approve before publishing. Editing the script, voice, title or description cancels approval.")
        if not _can_approve(session):
            raise AutoCreateError("The preview is out of date. Regenerate the voice and preview, then Approve again.")
        meta = session.get("metadata") or {}
        creator = session.get("creator") or ""
        problem = _valid_description(meta.get("description") or "", creator, session.get("license") or "")
        if problem:
            raise AutoCreateError(problem)
        score = _originality(session)
        if score.get("required") and not score.get("pass"):
            raise AutoCreateError(score.get("message") or "Originality score is below 50.")
        preview = session.get("preview") or {}
        path = _session_dir(sid) / str(preview.get("filename") or "preview.mp4")
        if not path.is_file():
            raise AutoCreateError("The preview file is missing. Regenerate the preview first.")
        return {"id": sid, "upload_id": session["upload_id"], "key": session.get("key"),
                "preview_path": path, "filename": "preview.mp4",
                "start": float(preview.get("start") or 0.0), "end": float(preview.get("end") or 0.0),
                "title": meta["title"], "description": meta["description"], "creator": creator,
                "privacy_default": "private", "originality": score}


def mark_published(sid: str, upload_id: str, filename: str, job_id: str):
    def apply(s):
        s["published"] = {"upload_id": upload_id, "filename": filename, "job_id": job_id, "at": _now()}
        s["approved"] = False
        s["approved_at"] = 0
        s["approved_revision"] = -1
    try:
        _mutate(sid, apply)
    except AutoCreateError:
        pass


def preview_path(sid: str) -> Path | None:
    """The current preview MP4 for a session, or None if it does not exist."""
    try:
        path = _session_dir(sid) / "preview.mp4"
    except AutoCreateError:
        return None
    return path if path.is_file() else None


def frame_path(sid: str, name: str) -> Path | None:
    """One sampled key-frame JPEG for a session (validated file name)."""
    if not FRAME_RE.match(name or ""):
        return None
    try:
        path = _session_dir(sid) / "frames" / name
    except AutoCreateError:
        return None
    return path if path.is_file() else None


# ------------------------------------------------------------------ cleanup
def _prune_sessions(keep: int = 30):
    root = _root()
    if not root.is_dir():
        return
    items = []
    for folder in root.iterdir():
        if folder.is_dir() and SESSION_RE.match(folder.name):
            try:
                items.append((folder.stat().st_mtime, folder))
            except OSError:
                pass
    items.sort(reverse=True)
    for _, folder in items[keep:]:
        shutil.rmtree(folder, ignore_errors=True)


def cleanup_old(cutoff: float):
    """Delete Auto Create sessions whose files are all older than the cutoff."""
    root = _root()
    if not root.is_dir():
        return
    for folder in list(root.iterdir()):
        if not folder.is_dir() or not SESSION_RE.match(folder.name):
            continue
        try:
            newest = max((p.stat().st_mtime for p in folder.rglob("*")), default=0)
            if newest < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


def cleanup_all():
    root = _root()
    if root.is_dir():
        for folder in list(root.iterdir()):
            try:
                shutil.rmtree(folder) if folder.is_dir() else folder.unlink()
            except OSError:
                pass
