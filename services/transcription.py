"""Speech-to-text with Faster-Whisper (runs locally, free, no API keys)."""
import json
import os
import wave
from pathlib import Path

import numpy as np

import config

_MODELS = {}
_LAST_DEVICE = "cpu"
MODEL_SIZES_MB = {"tiny": 75, "base": 145, "small": 480}
TERMINALS = ".?!…。？！؟।"


def _device_choice():
    """Pick the GPU when it is usable, otherwise the CPU (int8)."""
    forced = str(config.WHISPER_DEVICE or "").strip().lower()
    if forced and forced != "auto":
        return forced, config.WHISPER_COMPUTE_TYPE
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:
        pass
    return "cpu", config.WHISPER_COMPUTE_TYPE or "int8"


def get_model(name=None):
    """Load a speech model once. The first time it is downloaded automatically."""
    name = name or config.WHISPER_MODEL
    device, compute = _device_choice()
    global _LAST_DEVICE
    key = (name, device, compute)
    if key not in _MODELS:
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            raise RuntimeError("faster-whisper is not installed. In the command window run: "
                               "pip install -r requirements.txt")
        try:
            _MODELS[key] = WhisperModel(name, device=device, compute_type=compute)
        except Exception as exc:
            if device == "cuda":
                # A CUDA driver can be present while cuDNN is missing. Fall back
                # quietly so a GPU problem never blocks transcription.
                print(f"[speech] GPU unavailable ({exc}); using the CPU instead.")
                device, compute = "cpu", config.WHISPER_COMPUTE_TYPE or "int8"
                key = (name, device, compute)
                try:
                    _MODELS[key] = WhisperModel(name, device=device, compute_type=compute)
                except Exception as exc2:
                    raise RuntimeError(
                        f"Could not load the speech model '{name}'. The first run needs an internet connection to "
                        f"download it (about {MODEL_SIZES_MB.get(name, '?')} MB). Details: {exc2}")
            else:
                raise RuntimeError(
                    f"Could not load the speech model '{name}'. The first run needs an internet connection to "
                    f"download it (about {MODEL_SIZES_MB.get(name, '?')} MB). Details: {exc}")
    _LAST_DEVICE = device
    return _MODELS[key]


def load_wav(wav_path) -> np.ndarray:
    """Read our 16 kHz mono WAV into memory as float32 numbers.

    Giving Whisper the audio directly means it never needs PyAV to decode files.
    """
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != 16000:
            raise ValueError("Audio must be 16 kHz mono 16-bit WAV (the app creates this automatically).")
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def detect_language(model, audio) -> tuple:
    """Guess the spoken language from speech only, not from music or silence.

    Whisper's built-in guess looks at the first 30 seconds. On music-heavy
    compilations that is often noise, which is how English videos ended up
    with Arabic subtitles. We remove non-speech first and compare up to four
    minutes of real talking. Returns (language, probability); language is None
    when detection could not run.
    """
    try:
        language, probability, _ = model.detect_language(
            audio=audio, vad_filter=True, language_detection_segments=8,
            language_detection_threshold=0.6)
    except Exception:
        return None, None
    return language, round(float(probability), 3)


def transcribe(wav_path, duration: float, on_progress=None, model_name=None, language=None) -> dict:
    """Return {'language', 'language_probability', 'segments': [{start,end,text,words:[...]}]}.

    ``language`` is an optional ISO code ("en", "ur", ...). When it is empty the
    language is detected automatically from speech.
    """
    model = get_model(model_name)
    audio = load_wav(wav_path)
    forced = str(language or config.WHISPER_LANGUAGE or "").strip() or None
    if forced:
        detected, confidence, low_confidence = forced, None, False
    else:
        detected, confidence = detect_language(model, audio)
        low_confidence = bool(confidence is not None and confidence < 0.6)
    seg_iter, info = model.transcribe(
        audio, language=detected, word_timestamps=True,
        vad_filter=True, beam_size=1, condition_on_previous_text=False)
    segments = []
    for seg in seg_iter:
        # skip likely hallucinations (text invented over silence/noise)
        if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
            continue
        words = [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word}
                 for w in (seg.words or [])]
        segments.append({"start": round(seg.start, 2), "end": round(seg.end, 2),
                         "text": seg.text.strip(), "words": words})
        if on_progress and duration > 0:
            on_progress(min(1.0, seg.end / duration))
    if on_progress:
        on_progress(1.0)
    return {"language": info.language,
            "language_probability": confidence if confidence is not None else 1.0,
            "language_forced": bool(forced),
            "language_low_confidence": low_confidence,
            "segments": segments, "model": model_name or config.WHISPER_MODEL,
            "language_requested": forced or "", "device": _LAST_DEVICE}


def build_sentences(segments: list) -> list:
    """Turn Whisper segments into complete sentences with exact timestamps.

    Sentence ends at . ? ! (or a long pause), so clips never cut a sentence in half.
    """
    words = []
    for seg in segments:
        if seg.get("words"):
            words.extend(seg["words"])
        elif seg.get("text"):   # fallback: no word timestamps, use the whole segment
            words.append({"start": seg["start"], "end": seg["end"], "word": " " + seg["text"]})

    sentences, cur = [], []

    def flush():
        if not cur:
            return
        text = "".join(w["word"] for w in cur).strip()
        if text:
            stripped = text.rstrip("\"')]» ")
            sentences.append({
                "start": cur[0]["start"], "end": cur[-1]["end"], "text": text, "words": len(cur),
                "terminal": bool(stripped) and stripped[-1] in TERMINALS,
                "question": bool(stripped) and stripped[-1] in "?？؟",
            })
        cur.clear()

    for idx, w in enumerate(words):
        cur.append(w)
        token = w["word"].strip().rstrip("\"')]»")
        nxt = words[idx + 1] if idx + 1 < len(words) else None
        gap = (nxt["start"] - w["end"]) if nxt else 99
        ends_here = bool(token) and token[-1] in TERMINALS
        too_long = (len(cur) >= 25 and gap > 0.25) or len(cur) >= 60
        if ends_here or gap > 1.2 or too_long:
            flush()
    flush()
    return sentences


def save_transcript(path, data: dict):
    Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
