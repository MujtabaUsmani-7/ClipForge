"""Visual analysis with OpenCV: scene cuts and on-screen activity.

FFmpeg decodes the video quickly into tiny grayscale frames (2 per second);
OpenCV then compares neighbouring frames. This keeps long videos fast and memory-light.
"""
import subprocess
import tempfile

import numpy as np

import config
from services.video_processor import ProcessingError, _NO_WINDOW, _require_tools

GRID = config.ANALYSIS_GRID_SECONDS
FRAME_W = 160


def analyze_visual(video_path, duration: float, width: int, height: int, on_progress=None) -> dict:
    try:
        import cv2
    except ImportError:
        raise RuntimeError("OpenCV is not installed. Run: pip install -r requirements.txt")

    ffmpeg, _ = _require_tools()
    frame_h = max(2, int(round(FRAME_W * height / width / 2)) * 2)
    frame_size = FRAME_W * frame_h
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(video_path), "-an",
           "-vf", f"fps={1 / GRID},scale={FRAME_W}:{frame_h}", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    errlog = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errlog, creationflags=_NO_WINDOW)

    expected = int(np.ceil(duration / GRID))
    motion, cuts = [], []
    prev, prev_hist = None, None
    idx = 0
    try:
        while True:
            buf = proc.stdout.read(frame_size)
            if len(buf) < frame_size:
                break
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(frame_h, FRAME_W)
            hist = cv2.calcHist([frame], [0], None, [32], [0, 256])
            cv2.normalize(hist, hist)
            if prev is None:
                motion.append(0.0)
            else:
                diff = float(cv2.absdiff(frame, prev).mean()) / 255.0
                corr = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL))
                if diff > 0.12 and corr < 0.8:         # sudden total change = scene cut
                    cuts.append(round(idx * GRID, 2))
                    motion.append(motion[-1] if motion else 0.0)
                else:
                    motion.append(diff)
            prev, prev_hist = frame, hist
            idx += 1
            if on_progress and expected:
                on_progress(min(1.0, idx / expected))
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
    if idx == 0:
        errlog.seek(0)
        detail = errlog.read().decode("utf-8", "ignore").strip()[-200:] or "no frames decoded"
        errlog.close()
        raise ProcessingError(f"Visual analysis failed: {detail}")
    errlog.close()

    motion = np.array(motion, dtype=np.float32)
    if len(motion) < expected:
        motion = np.pad(motion, (0, expected - len(motion)))
    motion = motion[:expected]
    scale = max(float(np.percentile(motion, 95)), 1e-4)       # normalise per video
    activity = np.clip(motion / scale, 0, 1)
    if on_progress:
        on_progress(1.0)
    return {"activity": activity.astype(np.float32), "cuts": np.array(cuts, dtype=np.float32)}
