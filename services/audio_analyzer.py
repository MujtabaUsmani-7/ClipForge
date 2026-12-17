"""Audio analysis: loudness, excitement, silence and crowd-reaction (laughter/applause-like) signals.

Everything is measured on a grid of GRID seconds (default 0.5 s).
IMPORTANT: laughter/applause detection here is a simple HEURISTIC, not a trained model.
It is only ONE signal among several and can be wrong.
"""
import wave

import numpy as np

import config

GRID = config.ANALYSIS_GRID_SECONDS
SR = 16000
WIN = int(SR * GRID)
ENV_STEP = 320                      # 20 ms envelope steps (50 per second)
ENV_PER_WIN = WIN // ENV_STEP


def _rolling_median(x: np.ndarray, size: int) -> np.ndarray:
    pad = size // 2
    padded = np.pad(x, (pad, pad), mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(padded, size)
    return np.median(windows, axis=1)[: len(x)]


def _smooth(x: np.ndarray, n: int) -> np.ndarray:
    if n <= 1 or len(x) == 0:
        return x
    return np.convolve(x, np.ones(n) / n, mode="same")


def analyze_audio(wav_path, on_progress=None) -> dict:
    """Return arrays (one value per GRID seconds) describing the audio."""
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != SR:
            raise ValueError("Audio must be 16 kHz mono 16-bit WAV (the app creates this automatically).")
        total = wf.getnframes()
        db_parts, flat_parts, env_parts = [], [], []
        chunk_windows = 240                         # ~2 minutes per chunk keeps memory small
        done = 0
        hann = np.hanning(WIN).astype(np.float32)
        lo, hi = 50, 3000                           # use 100 Hz - 6 kHz for the spectrum
        while True:
            raw = wf.readframes(chunk_windows * WIN)
            if not raw:
                break
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            usable = (len(arr) + WIN - 1) // WIN * WIN
            if usable != len(arr):
                arr = np.pad(arr, (0, usable - len(arr)))
            frames = arr.reshape(-1, WIN)
            rms = np.sqrt(np.mean(frames ** 2, axis=1))
            db_parts.append(20 * np.log10(rms + 1e-9))
            power = np.abs(np.fft.rfft(frames * hann, axis=1)[:, lo:hi]) ** 2 + 1e-12
            flat_parts.append(np.exp(np.mean(np.log(power), axis=1)) / np.mean(power, axis=1))
            env = np.sqrt(np.mean(frames.reshape(len(frames), ENV_PER_WIN, ENV_STEP) ** 2, axis=2))
            env_parts.append(env.reshape(-1))
            done += len(raw) // 2
            if on_progress and total:
                on_progress(min(1.0, done / total))

    if not db_parts:
        raise ValueError("The audio file is empty.")
    db = np.concatenate(db_parts)
    flat = np.concatenate(flat_parts)
    env = np.concatenate(env_parts)
    n = len(db)

    # --- silence & excitement (relative to the local 60-second loudness) ---
    silence = (db < -50) | (db < np.median(db) - 25)
    baseline = _rolling_median(db, 121)
    excitement = np.clip((db - baseline) / 6.0, 0, 1)
    excitement[silence] = 0
    excitement = _smooth(excitement, 3)

    # --- crowd reaction heuristics ---
    p50, p95 = np.percentile(flat, 50), np.percentile(flat, 95)
    noisy = np.clip((flat - p50) / max(p95 - p50, 1e-9), 0, 1)       # broadband = applause/noise-like
    applause = _smooth(noisy * (excitement > 0.25), 3)

    # rhythmic bursts (3-8 Hz) in the loudness envelope = laughter-like pulsing
    env_pad = np.pad(env, (50, 50 + ENV_PER_WIN), mode="edge")
    win2s = np.lib.stride_tricks.sliding_window_view(env_pad, 100)[:: ENV_PER_WIN][:n]
    win2s = win2s - win2s.mean(axis=1, keepdims=True)
    spec = np.abs(np.fft.rfft(win2s * np.hanning(100), axis=1)) ** 2   # 0.5 Hz per bin
    band = spec[:, 6:17].sum(axis=1)
    modulation = band / (spec[:, 1:].sum(axis=1) + 1e-12)
    mod_norm = np.clip((modulation - np.percentile(modulation, 60)) /
                       max(np.percentile(modulation, 95) - np.percentile(modulation, 60), 1e-9), 0, 1)
    laughter = _smooth(mod_norm * (excitement > 0.35) * (1 - applause), 3)
    reaction = np.clip(np.maximum(applause, laughter * 0.8), 0, 1)

    return {"db": db.astype(np.float32), "excitement": excitement.astype(np.float32),
            "silence": silence.astype(np.float32), "reaction": reaction.astype(np.float32),
            "applause": applause.astype(np.float32), "laughter": laughter.astype(np.float32)}
