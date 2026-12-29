"""Automatic framing: find the speaker(s) with OpenCV and plan a virtual camera for a clip.

How it works (honest summary):
  1. Sample the clip several times per second and look for faces (neural-network detector,
     Haar fallbacks, then a head-and-shoulders person detector when no face is visible).
  2. Use the audio envelope to decide WHEN somebody is speaking, and match each face's mouth
     movement against that envelope to decide WHO is speaking. Switches are ignored during
     silence, so background noise cannot move the camera.
  3. Plan the whole clip offline: long steady shots joined by a few short, deliberate moves.
     A speaker change is a CUT at the next pause or sentence start, never a slide across the
     picture. Pan style (Calm / Natural / Dynamic) sets the minimum hold and moves per minute.
  4. Frame faces with the eyes near the upper third, a little look-room toward the other
     person, and an automatic zoom so faces keep a similar size.
  5. For two-person videos, optionally stack the speakers (one above the other) so the camera
     never has to move at all.
  6. Render a small, slow punch-in around audio emphasis moments.

Limits: it is a heuristic. Mouth movement, gaze and body detection can be wrong, and people
facing away may be missed. You can always choose a fixed crop, a stacked view or move the crop
by hand in the Edit window.
"""
import math
import subprocess
import tempfile
import threading
from pathlib import Path

import numpy as np

from services.video_processor import ProcessingError, _NO_WINDOW, _require_tools

MODELS = Path(__file__).resolve().parent.parent / "models"
CASCADE_FILE = MODELS / "haarcascade_frontalface_default.xml"
PROFILE_FILE = MODELS / "haarcascade_profileface.xml"
DNN_PROTO = MODELS / "deploy.prototxt"
DNN_MODEL = MODELS / "res10_300x300_ssd_iter_140000.caffemodel"

FRAME_W = 800            # frames are analysed at this width
MAX_ZOOM = 4.0
AUTO_MAX_ZOOM = 2.2
FACE_TARGET_SHARE = 0.30  # a face should take roughly this share of the crop height

# Pan styles: how often the virtual operator is allowed to make a deliberate move.
PAN_STYLES = {
    "calm":    {"hold": 2.4, "max_moves": 2,  "move": 0.65, "deadzone": 0.12, "min_run": 2.4},
    "natural": {"hold": 1.5, "max_moves": 6,  "move": 0.45, "deadzone": 0.08, "min_run": 1.5},
    "dynamic": {"hold": 1.0, "max_moves": 12, "move": 0.32, "deadzone": 0.05, "min_run": 1.0},
}

# ------------------------------------------------------------------ geometry helpers
def window_size(src_w, src_h, fmt, zoom=1.0):
    """Size (in source pixels, may be fractional) of the crop window for this format and zoom."""
    target = 9 / 16 if fmt == "vertical" else 16 / 9
    if src_w / src_h >= target:
        wh, ww = float(src_h), src_h * target
    else:
        ww, wh = float(src_w), src_w / target
    z = max(1.0, min(MAX_ZOOM, float(zoom or 1.0)))
    return ww / z, wh / z


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ------------------------------------------------------------------ face finding
class _Finder:
    def __init__(self):
        import cv2
        self.cv2 = cv2
        self.lock = threading.Lock()      # OpenCV's neural network is NOT safe to use from two threads at once
        self.net = None
        if DNN_PROTO.exists() and DNN_MODEL.exists() and hasattr(cv2.dnn, "readNetFromCaffe"):
            try:
                self.net = cv2.dnn.readNetFromCaffe(str(DNN_PROTO), str(DNN_MODEL))
            except Exception:
                self.net = None
        front = cv2.CascadeClassifier(str(CASCADE_FILE))
        prof = cv2.CascadeClassifier(str(PROFILE_FILE))
        self.frontal = None if front.empty() else front
        self.profile = None if prof.empty() else prof
        self.hog = None
        try:                          # head-and-shoulders fallback when the face is turned away
            hog = cv2.HOGDescriptor()
            hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
            self.hog = hog
        except Exception:
            self.hog = None
        self.backend = "dnn" if self.net is not None else ("haar" if self.frontal is not None else "none")

    def _dnn(self, img, min_conf):
        cv2 = self.cv2
        h, w = img.shape[:2]
        blob = cv2.dnn.blobFromImage(cv2.resize(img, (300, 300)), 1.0, (300, 300), (104.0, 177.0, 123.0))
        self.net.setInput(blob)
        out = self.net.forward()[0, 0]
        faces = []
        for d in out:
            conf = float(d[2])
            if conf < min_conf:
                continue
            x1, y1, x2, y2 = d[3] * w, d[4] * h, d[5] * w, d[6] * h
            fw, fh = x2 - x1, y2 - y1
            if fw < 0.02 * w or fh < 4 or fw > 0.9 * w or not 0.45 < fw / fh < 1.4:
                continue
            faces.append((x1, y1, fw, fh, conf))
        return faces

    @staticmethod
    def _nms(faces):
        faces = sorted(faces, key=lambda f: -f[4])
        keep = []
        for f in faces:
            ok = True
            for k in keep:
                ix = max(0, min(f[0] + f[2], k[0] + k[2]) - max(f[0], k[0]))
                iy = max(0, min(f[1] + f[3], k[1] + k[3]) - max(f[1], k[1]))
                inter = ix * iy
                if inter / (f[2] * f[3] + k[2] * k[3] - inter + 1e-9) > 0.35:
                    ok = False
                    break
            if ok:
                keep.append(f)
        return keep

    def find(self, bgr, allow_person=False, thorough=True):
        """Return faces as (x, y, w, h, confidence) in pixels of `bgr` (one caller at a time)."""
        with self.lock:
            faces = self._find(bgr, thorough)
            if not faces and allow_person and self.hog is not None:
                faces = self._people(bgr)
        return sorted(faces, key=lambda f: -f[4])[:12]      # a talking-head video never has dozens of faces

    def _people(self, bgr):
        """Coarse head-and-shoulders boxes from the HOG person detector (turn-away fallback)."""
        cv2 = self.cv2
        try:
            H, W = bgr.shape[:2]
            scale = min(1.0, 320.0 / W)
            small = cv2.resize(bgr, (int(W * scale) // 2 * 2, int(H * scale) // 2 * 2))
            rects, _ = self.hog.detectMultiScale(small, winStride=(16, 16), padding=(8, 8), scale=1.1)
            out = []
            for (x, y, w, h) in rects:
                # keep the top of the person box: head plus shoulders
                hx, hy = x / scale, y / scale
                hw, hh = (w * 0.62) / scale, (h * 0.42) / scale
                cx = hx + (w / scale) / 2
                out.append((cx - hw / 2, hy, hw, hh, 0.35, True))
            return self._nms(out)
        except Exception:
            return []

    def _find(self, bgr, thorough=True):
        cv2 = self.cv2
        H, W = bgr.shape[:2]
        faces = []
        if self.net is not None:
            faces = self._dnn(bgr, 0.55)
            if not faces and thorough and W / H > 1.3:     # small faces in wide shots: look at zoomed tiles
                tw = H
                n = min(5, max(2, math.ceil(W / (tw * 0.7))))
                for sx in np.linspace(0, W - tw, n).astype(int):
                    for (x, y, w, h, c) in self._dnn(bgr[:, sx:sx + tw], 0.62):
                        faces.append((x + sx, y, w, h, c))
                faces = self._nms(faces)
        if not faces and (self.frontal is not None or self.profile is not None):
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            scale = min(1.0, 480.0 / W)                    # Haar on a smaller copy is much faster
            small = cv2.resize(gray, (int(W * scale) // 2 * 2, int(H * scale) // 2 * 2)) if scale < 0.99 else gray
            min_sz = (max(16, small.shape[1] // 30),) * 2
            found = []
            if self.frontal is not None:
                found += [tuple(r) for r in self.frontal.detectMultiScale(small, 1.15, 5, minSize=min_sz)]
            if self.profile is not None and not found:
                found += [tuple(r) for r in self.profile.detectMultiScale(small, 1.15, 4, minSize=min_sz)]
                flipped = cv2.flip(small, 1)
                found += [(small.shape[1] - x - w, y, w, h) for (x, y, w, h) in self.profile.detectMultiScale(flipped, 1.15, 4, minSize=min_sz)]
            inv = 1.0 / scale
            faces = self._nms([(x * inv, y * inv, w * inv, h * inv, 0.6) for (x, y, w, h) in found])
        return faces


_FINDER = None
_FINDER_LOCK = threading.Lock()


def get_finder():
    global _FINDER
    with _FINDER_LOCK:
        if _FINDER is None:
            _FINDER = _Finder()
    return _FINDER


# ------------------------------------------------------------------ audio envelope
def _audio_envelope(video_path, start, dur, fps):
    """Short-term loudness and a speech/silence flag, one value per video sample."""
    n = max(1, int(round(dur * fps)))
    try:
        ffmpeg, _ = _require_tools()
        sr = 8000
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{start:.3f}",
               "-t", f"{dur:.3f}", "-i", str(video_path), "-vn", "-ac", "1", "-ar", str(sr),
               "-f", "s16le", "pipe:1"]
        errlog = tempfile.TemporaryFile()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errlog, creationflags=_NO_WINDOW)
        try:
            raw = proc.stdout.read()
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
            errlog.close()
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        hop = max(1, int(sr / fps))
        m = len(x) // hop
        if m < 2:
            raise ValueError("no audio")
        frames = x[:m * hop].reshape(m, hop)
        env = np.sqrt((frames * frames).mean(axis=1))
        k = max(1, int(round(0.35 * fps)))               # smooth over ~0.35 s
        env = np.convolve(env, np.ones(k) / k, mode="same")
        env = np.interp(np.linspace(0, len(env) - 1, n), np.arange(len(env)), env)
        peak = float(np.percentile(env, 95))
        env = env / max(peak, 1e-4)
        floor = float(np.percentile(env, 20))
        speech = env > max(0.10, floor + 0.18)
    except Exception:
        env = np.zeros(n, np.float32)
        speech = np.ones(n, dtype=bool)                  # no audio: fall back to mouth movement only
    return [float(v) for v in env], [bool(v) for v in speech]


# ------------------------------------------------------------------ sampling the clip
def sample_faces(video_path, start, end, src_w, src_h, sample_fps):
    """Decode the clip at `sample_fps` and collect faces, mouth activity, audio and shot cuts."""
    import cv2
    finder = get_finder()
    if finder.backend == "none":
        raise RuntimeError("No face detector is available (check the models folder).")
    ffmpeg, _ = _require_tools()
    dur = max(1.0, end - start)
    fh = max(2, int(round(FRAME_W * src_h / src_w / 2)) * 2)
    size = FRAME_W * fh * 3
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
           "-i", str(video_path), "-an", "-vf", f"fps={sample_fps:.4f},scale={FRAME_W}:{fh}",
           "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]
    errlog = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errlog, creationflags=_NO_WINDOW)
    samples, heat, prev_gray, prev_hist = [], np.zeros((36, 64), np.float32), None, None
    env, speech = _audio_envelope(video_path, start, dur, sample_fps)
    i = 0
    no_face = 0
    person_calls = 0                  # per-clip HOG budget (resets for every clip, never global)
    PERSON_BUDGET = 16
    person_every = max(1, int(round(sample_fps * 2.0)))
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(fh, FRAME_W, 3)
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            hist = cv2.calcHist([gray], [0], None, [32], [0, 256])
            cv2.normalize(hist, hist)
            cut, diff = False, None
            if prev_gray is not None:
                diff = cv2.absdiff(gray, prev_gray)
                if float(diff.mean()) / 255 > 0.2 and cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL) < 0.8:
                    cut = True
                else:
                    heat += cv2.resize(diff, (64, 36), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
            allow_person = (no_face >= max(2, int(round(sample_fps))) and i % person_every == 0
                            and person_calls < PERSON_BUDGET)
            if allow_person:
                person_calls += 1
            found = finder.find(frame, allow_person=allow_person, thorough=(i % 3 == 0))
            no_face = 0 if found else no_face + 1
            faces = []
            for item in found:
                x, y, w, h, conf = item[:5]
                body = bool(item[5]) if len(item) > 5 else False
                act = 0.0
                if diff is not None and not cut and not body:  # mouth region = lower part of the face box
                    y0, y1 = int(max(0, y + 0.55 * h)), int(min(fh, y + h))
                    x0, x1 = int(max(0, x + 0.2 * w)), int(min(FRAME_W, x + 0.8 * w))
                    if y1 > y0 and x1 > x0:
                        act = float(diff[y0:y1, x0:x1].mean()) / 255
                faces.append({"cx": (x + w / 2) / FRAME_W, "cy": (y + h / 2) / fh, "w": w / FRAME_W, "h": h / fh,
                              "conf": conf, "act": act, "body": body})
            samples.append({"t": i / sample_fps, "faces": faces, "cut": cut,
                            "env": env[i] if i < len(env) else 0.0,
                            "speech": speech[i] if i < len(speech) else True})
            prev_gray, prev_hist = gray, hist
            i += 1
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        errlog.close()
    if not samples:
        raise ProcessingError("Could not read frames to find the speaker.")
    return samples, heat

# ------------------------------------------------------------------ choosing who to follow
def _choose_targets(samples, wn):
    """Per-sample chosen speaker (cx, cy, w, h) plus ids, people count and switch count.

    A switch is only allowed while the audio says somebody is speaking, and the chosen face
    must have more mouth movement than the current one. This is what removes most wrong cuts.
    """
    tracks, next_id, cur, pending, pend_n = [], 1, None, None, 0
    targets, ids, max_people, switches = [], [], 0, 0
    prev_faces = []
    fps = 1.0 / max(1e-3, (samples[1]["t"] - samples[0]["t"])) if len(samples) > 1 else 2.0
    min_switch = max(2, int(round(0.5 * fps)))
    min_hold_samples = max(2, int(round(0.8 * fps)))
    cur_since = -10 ** 9
    for i, s in enumerate(samples):
        faces = s["faces"]
        if (not s["cut"] and prev_faces and faces and
                all(min(math.hypot(f["cx"] - p["cx"], f["cy"] - p["cy"]) for p in prev_faces) > 0.25 for f in faces)):
            s["cut"] = True                              # everybody jumped far away at once = a shot change
        if s["cut"]:
            tracks, cur, pending, pend_n, cur_since = [], None, None, 0, -10 ** 9
            for f in faces:
                f["act"] = 0.0
        prev_faces = faces
        max_people = max(max_people, len(faces))
        used = set()
        for f in sorted(faces, key=lambda f: -f["conf"]):
            best, bd = None, 0.18
            for tr in tracks:
                if tr["id"] in used:
                    continue
                d = math.hypot(f["cx"] - tr["cx"], (f["cy"] - tr["cy"]) * 0.6)
                if d < bd:
                    best, bd = tr, d
            if best is None:
                if f.get("body"):
                    continue                              # body-only guess: never start a new track (false positives)
                best = {"id": next_id, "act": 0.0, "voice": 0.0}
                next_id += 1
                tracks.append(best)
            if f.get("body"):
                f["cx"] = best["cx"]                      # keep the last known face x; body boxes only help y
            used.add(best["id"])
            best.update(cx=f["cx"], cy=f["cy"], w=f["w"], h=f["h"], last=i)
            best["act"] = 0.7 * best["act"] + 0.3 * f["act"]
            # voice alignment: mouth movement weighted by how loud the audio is at this moment
            best["voice"] = 0.65 * best["voice"] + 0.35 * (f["act"] * (0.2 + 0.8 * s["env"]))
        keep = max(4, int(1.2 * fps))
        tracks = [t for t in tracks if i - t["last"] <= keep or
                  (t["id"] == cur and i - t["last"] <= max(keep, int(4.0 * fps)))]
        vis = [t for t in tracks if t["last"] == i]
        if not vis:
            targets.append(None)
            ids.append(cur)                             # hold/interpolate the current speaker, never guess
            continue
        left = min(t["cx"] - t["w"] / 2 for t in vis)
        right = max(t["cx"] + t["w"] / 2 for t in vis)
        if len(vis) >= 2 and right - left <= 0.85 * wn:          # everyone fits: keep them all in view
            targets.append({"cx": (left + right) / 2, "cy": sum(t["cy"] for t in vis) / len(vis),
                            "w": right - left, "h": max(t["h"] for t in vis)})
            ids.append("G")
            cur, pending, pend_n = None, None, 0
            continue
        top = max(vis, key=lambda t: (t["voice"] + 0.002) * (0.55 + 0.45 * t["w"]))
        cur_tr = next((t for t in tracks if t["id"] == cur), None) if cur is not None else None
        cur_vis = next((t for t in vis if t["id"] == cur), None)
        if cur is None:
            cur, cur_since, cur_vis = top["id"], i, top
        elif cur_vis is None:
            # The current speaker is not detected in this sample. If the nearest visible face is
            # about where they were, it is the same person after a detection gap - re-adopt that
            # position silently instead of cutting.
            gap = i - cur_tr["last"] if cur_tr is not None else 10 ** 6
            near = (cur_tr is not None and gap <= max(6, int(2.5 * fps)) and
                    math.hypot(top["cx"] - cur_tr["cx"], (top["cy"] - cur_tr["cy"]) * 0.6)
                    <= 0.32 + 0.015 * min(10, gap) and
                    max(top["h"], cur_tr["h"]) / max(1e-3, min(top["h"], cur_tr["h"])) <= 1.9)
            if near:
                if top["id"] != cur:
                    top["id"] = cur
                    tracks = [t for t in tracks if t is not top and t["id"] != cur]
                cur_vis, pending, pend_n = top, None, 0
            elif s["speech"] and top["voice"] > 0.0015:
                pend_n = pend_n + 1 if pending == top["id"] else 1
                pending = top["id"]
                if pend_n >= min_switch and i - cur_since >= min_hold_samples:
                    cur, cur_since, pending, pend_n = pending, i, None, 0
                    switches += 1
                    cur_vis = top
                else:
                    targets.append(None)
                    ids.append(cur)
                    continue
            else:
                pending, pend_n = None, 0
                targets.append(None)
                ids.append(cur)
                continue
        else:
            if top["id"] != cur and not s["speech"]:
                pending, pend_n = None, 0                    # silence: never move the camera
            elif top["id"] != cur:
                same = (math.hypot(top["cx"] - cur_vis["cx"], (top["cy"] - cur_vis["cy"]) * 0.6) < 0.32 and
                        max(top["h"], cur_vis["h"]) / max(1e-3, min(top["h"], cur_vis["h"])) <= 1.9)
                if same:
                    pending, pend_n = None, 0                # duplicate box for the same person
                elif top["voice"] > 1.35 * cur_vis["voice"] + 0.0015:
                    pend_n = pend_n + 1 if pending == top["id"] else 1
                    pending = top["id"]
                    if pend_n >= min_switch and i - cur_since >= min_hold_samples:
                        cur, cur_since, pending, pend_n = pending, i, None, 0
                        switches += 1
                        cur_vis = top
                else:
                    pending, pend_n = None, 0
            else:
                pending, pend_n = None, 0
        tr = next(t for t in vis if t["id"] == cur)
        targets.append({"cx": tr["cx"], "cy": tr["cy"], "w": tr["w"], "h": tr["h"]})
        ids.append(cur)
    return targets, ids, max_people, switches


def _interp(values):
    """Fill missing (None) targets by linear interpolation, so a lost face drifts instead of freezing."""
    known = [i for i, v in enumerate(values) if v is not None]
    if not known:
        return None
    if len(known) == 1:
        return [values[known[0]]] * len(values)
    idx = np.array(known, dtype=np.float64)
    arr = np.array([values[i] for i in known], dtype=np.float64)
    allidx = np.arange(len(values), dtype=np.float64)
    out = np.empty((len(values), arr.shape[1]), dtype=np.float64)
    for d in range(arr.shape[1]):
        out[:, d] = np.interp(allidx, idx, arr[:, d])
    out[allidx < idx[0]] = np.median(arr, axis=0)       # before the first face: use the usual position
    out[allidx > idx[-1]] = arr[-1]
    return [tuple(row) for row in out]


def _fill_ids(ids):
    out, last = [], None
    for v in ids:
        if v is not None:
            last = v
        out.append(last)
    first = next((v for v in ids if v is not None), "G")
    return [first if v is None else v for v in out]


def _two_people(samples):
    """Two stable head boxes, but only if both people are seen *together* often enough.

    A single person walking across the frame can look like two clusters over time. Stacking
    two crops of the same person is worse than useless, so require several samples where two
    similar-sized, clearly separated faces are visible at the same moment.
    """
    pairs = []
    for s in samples:
        cand = [f for f in s["faces"] if not f.get("body") and f["conf"] >= 0.5
                and f["h"] >= 0.03 and f["w"] >= 0.02]
        best = None
        for i in range(len(cand)):
            for j in range(i + 1, len(cand)):
                a, b = cand[i], cand[j]
                sep = math.hypot(a["cx"] - b["cx"], (a["cy"] - b["cy"]) * 0.6)
                if sep < 0.16:
                    continue
                ratio = max(a["h"], b["h"]) / max(1e-3, min(a["h"], b["h"]))
                if ratio > 2.0 or abs(a["cy"] - b["cy"]) > 0.32:
                    continue
                if best is None or sep > best[0]:
                    best = (sep, a, b)
        if best:
            pairs.append((s["t"], best[1], best[2]))
    if len(pairs) < max(3, int(round(0.06 * len(samples)))):
        return None
    if pairs[-1][0] - pairs[0][0] < 1.0:
        return None

    dx = float(np.median([abs(a["cx"] - b["cx"]) for _, a, b in pairs]))
    dy = float(np.median([abs(a["cy"] - b["cy"]) for _, a, b in pairs]))
    axis = "cx" if dx >= 0.14 else ("cy" if dy >= 0.14 else None)
    if axis is None:
        return None
    split = float(np.median([(a[axis] + b[axis]) / 2 for _, a, b in pairs]))
    groups = [[], []]
    for _, a, b in pairs:
        groups[0 if a[axis] < split else 1].append(a)
        groups[0 if b[axis] < split else 1].append(b)
    if min(len(g) for g in groups) < 3:
        return None
    people = []
    for g in groups:
        people.append({"cx": float(np.median([f["cx"] for f in g])),
                       "cy": float(np.median([f["cy"] for f in g])),
                       "w": float(np.median([f["w"] for f in g])),
                       "h": float(np.median([f["h"] for f in g]))})
    if abs(people[0]["cx"] - people[1]["cx"]) < 0.12 and abs(people[0]["cy"] - people[1]["cy"]) < 0.10:
        return None
    return sorted(people, key=lambda p: p["cy"])


def _change_points(samples, sentences, start, end):
    """Times where a cut is allowed: sentence starts, sentence ends and the middle of pauses."""
    dur = max(1.0, end - start)
    pts = {0.0, dur}
    fps = 1.0 / max(1e-3, (samples[1]["t"] - samples[0]["t"])) if len(samples) > 1 else 2.0
    speech = [s["speech"] for s in samples]
    n = len(speech)
    i = 0
    while i < n:
        if not speech[i]:
            j = i
            while j < n and not speech[j]:
                j += 1
            if (j - i) >= max(2, int(round(0.12 * fps))):
                a = samples[i]["t"]
                b = samples[min(n - 1, j)]["t"]
                pts.add((a + b) / 2)
            i = j
        else:
            if i > 0 and not speech[i - 1]:
                pts.add(samples[i]["t"])
            i += 1
    for sent in (sentences or []):
        try:
            a, b = float(sent["start"]) - start, float(sent["end"]) - start
        except (KeyError, TypeError, ValueError):
            continue
        if 0.05 < a < dur:
            pts.add(a)
        if 0.05 < b < dur:
            pts.add(b)
        if 0.05 < a and 0.05 < b and b - a < 0.5:
            pts.add((a + b) / 2)
    out = []
    for t in sorted(pts):
        if not out or t - out[-1] > 0.08:
            out.append(t)
    return out


def _next_change(t, points):
    import bisect
    i = bisect.bisect_left(points, t - 1e-6)
    return points[i] if i < len(points) else None


def _compose_path(des_x, des_y, ids, times, style, change_points, hard_cuts, bounds, wn, hn):
    """Walk the whole clip and build long holds + short moves. Speaker changes are cuts."""
    n = len(des_x)
    lo_x, hi_x, lo_y, hi_y = bounds
    outx, outy = np.empty(n), np.empty(n)
    curx, cury = float(des_x[0]), float(des_y[0])
    cur_id = ids[0]
    moving, pending = None, None
    last_move = -10 ** 9
    moves = []
    switch_cuts = 0
    dt = float(times[1] - times[0]) if n > 1 else 1.0
    fps = float(n) / max(1e-6, float(times[-1]) + dt)
    hold = max(1, int(round(style["hold"] * fps)))
    move_frames = max(1, int(round(style["move"] * fps)))
    dead_x, dead_y = style["deadzone"] * wn, style["deadzone"] * hn
    minute = int(round(60 * fps))

    def prune(f):
        while moves and moves[0] < f - minute:
            moves.pop(0)

    def budget(f):
        prune(f)
        while len(moves) >= style["max_moves"]:
            f = max(f, moves[0] + minute + 1)
            prune(f)
        return f

    for f in range(n):
        if ids[f] != cur_id and pending is None:
            moving = None
            if f in hard_cuts:                      # the video itself cut: snap with it
                cur_id, curx, cury = ids[f], float(des_x[f]), float(des_y[f])
                last_move = f
            else:
                sched = budget(max(f, last_move + hold))
                cp = _next_change(sched / fps, change_points)
                if cp is not None and cp <= sched / fps + 2.5:
                    sched = max(sched, int(round(cp * fps)))
                if sched < n - 2:
                    pending = (sched, float(des_x[f]), float(des_y[f]), ids[f])
                else:
                    cur_id = ids[f]
        if pending is not None:
            if ids[f] == cur_id and ids[f] != pending[3]:
                pending = None
            elif f >= pending[0]:
                curx, cury, cur_id = float(pending[1]), float(pending[2]), pending[3]
                last_move = f
                moves.append(f)
                switch_cuts += 1
                pending = None
        if moving is not None:
            a, b, x0, y0, x1, y1 = moving
            p = _clamp((f - a) / max(1, b - a), 0.0, 1.0)
            e = p * p * (3 - 2 * p)                    # smooth, deliberate move
            curx, cury = x0 + (x1 - x0) * e, y0 + (y1 - y0) * e
            if f >= b:
                moving = None
        if pending is None and moving is None and ids[f] == cur_id:
            if abs(des_x[f] - curx) > dead_x or abs(des_y[f] - cury) > dead_y:
                if f - last_move >= hold:
                    sched = budget(f)
                    if sched <= f + 1:
                        moving = (sched, sched + move_frames, curx, cury, float(des_x[f]), float(des_y[f]))
                        last_move = sched
                        moves.append(sched)
        outx[f] = _clamp(curx, lo_x, hi_x)
        outy[f] = _clamp(cury, lo_y, hi_y)
    return outx, outy, len(moves), switch_cuts


def _punch_points(env, speech, fps):
    """Small, slow punch-ins around loud/emphatic speech moments."""
    e = np.asarray(env, dtype=np.float64)
    sp = np.asarray(speech, dtype=bool)
    if e.size < max(4, int(fps)) or float(e.max()) <= 0:
        return []
    k = max(1, int(round(0.4 * fps)))
    e = np.convolve(e, np.ones(k) / k, mode="same")
    thresh = max(0.42, float(np.percentile(e, 86)))
    want = max(2, int(round(1.0 * fps)))
    chosen, last = [], -10 ** 9
    order = np.argsort(-e)
    for i in order:
        if e[i] < thresh or not sp[i] or i - last < want:
            continue
        chosen.append(int(i))
        last = i
        if len(chosen) >= 4:
            break
    out = []
    for i in sorted(chosen):
        t0 = max(0.0, i / fps - 0.8)
        t1 = i / fps + 0.9
        strength = round(_clamp(0.035 + 0.035 * float(e[i] - thresh) / max(1e-6, 1 - thresh), 0.03, 0.07), 3)
        out.append([round(t0, 2), round(t1, 2), strength])
    return out


def _make_stack(pair, src_w, src_h, fmt):
    """Two head-and-shoulders crops, top and bottom, that fill half the output each."""
    out_aspect = 9 / 16 if fmt == "vertical" else 16 / 9
    pane_aspect = out_aspect * 2.0                     # half-height pane
    panes = []
    for face in sorted(pair, key=lambda p: p["cy"]):
        ph = _clamp(face["h"] * 2.5, 0.10, 1.0)
        pw = pane_aspect * ph * (src_h / src_w)
        if pw > 1.0:
            pw = 1.0
            ph = pw * (src_w / src_h) / pane_aspect
        shift = 0.05 * face["w"] * (1 if face["cx"] < 0.5 else -1)
        cx = _clamp(face["cx"] + shift, pw / 2, 1 - pw / 2)
        cy = _clamp(face["cy"] + 0.12 * face["h"], ph / 2, 1 - ph / 2)
        panes.append({"x": round(cx - pw / 2, 5), "y": round(cy - ph / 2, 5),
                      "w": round(pw, 5), "h": round(ph, 5)})
    return panes


# ------------------------------------------------------------------ the public planner
def plan_framing(video_path, start, end, src_w, src_h, fmt="vertical", zoom=1.0, sample_fps=None,
                 path_fps=30.0, pan_style="natural", sentences=None, stack=False, stack_mode=False):
    """Find the speaker(s) and plan the camera. Positions are normalised (0..1) centres in the source frame.

    pan_style: calm | natural | dynamic.  sentences: transcript [{start, end}, ...] in video seconds.
    stack_mode: request the stacked two-speaker layout when two people are found.
    Returns {cx, cy, zoom, path, track_useful, people, pans, cuts, backend, note, path_preview,
             stack, stack_available, punch}."""
    style = PAN_STYLES.get(str(pan_style or "natural").lower(), PAN_STYLES["natural"])
    dur = max(1.0, end - start)
    sample_fps = sample_fps or min(3.0, 600.0 / dur)
    sample_fps = max(0.5, sample_fps)
    samples, heat = sample_faces(video_path, start, end, src_w, src_h, sample_fps)
    backend = get_finder().backend

    # auto zoom: keep a similar face size instead of always using the widest possible crop.
    # Only trust it when detections are frequent enough; sparse/false boxes would over-crop.
    all_h = [f["h"] for s in samples for f in s["faces"] if f["conf"] >= 0.5]
    covered = sum(1 for s in samples if any(f["conf"] >= 0.5 for f in s["faces"])) / max(1, len(samples))
    auto_zoom = zoom
    if all_h and covered >= 0.35 and float(zoom or 1.0) <= 1.001:
        auto_zoom = _clamp(FACE_TARGET_SHARE / max(1e-3, float(np.median(all_h))), 1.0, AUTO_MAX_ZOOM)
    ww, wh = window_size(src_w, src_h, fmt, auto_zoom)
    wn, hn = ww / src_w, wh / src_h
    can_x, can_y = wn < 0.999, hn < 0.999

    targets, ids, people, switches = _choose_targets(samples, wn)
    pair = _two_people(samples)
    pair_ok = bool(pair)
    if people >= 2 and not pair_ok:
        people = 1                                           # one glance of a second face is not a second speaker
    base = {"backend": backend, "people": people, "pans": 0, "cuts": 0, "path": None, "track_useful": False,
            "faces": sum(1 for t in targets if t is not None), "samples": len(samples),
            "zoom": round(float(auto_zoom), 3), "pan_style": str(pan_style or "natural").lower(),
            "stack": None, "stack_available": pair_ok, "punch": []}

    env = [s["env"] for s in samples]
    speech = [s["speech"] for s in samples]
    punch = _punch_points(env, speech, sample_fps)

    def ycenter(face_cy, face_h):
        if not can_y:
            return 0.5
        eye = face_cy - 0.12 * face_h              # eyes sit a little above the box centre
        return _clamp(eye + hn / 6, hn / 2, 1 - hn / 2)

    def xcenter(face_cx, face_w):
        if not can_x:
            return 0.5
        look = 0.05 * wn * (1 if face_cx < 0.5 else -1) if people > 1 else 0.0
        return _clamp(face_cx + look, wn / 2, 1 - wn / 2)

    if stack_mode and fmt == "vertical" and pair and pair_ok:
        panes = _make_stack(pair, src_w, src_h, fmt)
        cx = (panes[0]["x"] + panes[0]["w"] / 2 + panes[1]["x"] + panes[1]["w"] / 2) / 2
        cy = (panes[0]["y"] + panes[0]["h"] / 2 + panes[1]["y"] + panes[1]["h"] / 2) / 2
        return {**base, "cx": round(cx, 4), "cy": round(cy, 4), "path_preview": [], "track_useful": False,
                "stack": panes, "punch": punch,
                "note": "Two speakers found. Stacked view: one above the other, so the camera never moves."}

    filled = _interp([None if t is None else (t["cx"], t["cy"], t["w"], t["h"]) for t in targets])
    if filled is None:                                             # no face anywhere -> follow movement or centre
        import cv2
        smooth = cv2.GaussianBlur(heat, (5, 5), 0)
        peak = float(smooth.max())
        if peak / len(samples) < 0.012 or peak < 5 * float(smooth.mean()):
            return {**base, "cx": 0.5, "cy": 0.5, "path_preview": [], "punch": punch,
                    "note": "No face or movement found, so the crop is centred. Drag the box to position it."}
        cols, rows = heat.sum(axis=0), heat.sum(axis=1)
        cx = float((cols * (np.arange(64) + 0.5) / 64).sum() / cols.sum())
        cy = float((rows * (np.arange(36) + 0.5) / 36).sum() / rows.sum())
        return {**base, "cx": round(_clamp(cx, wn / 2, 1 - wn / 2), 4),
                "cy": round(ycenter(cy - 0.12, 0.2), 4), "path_preview": [], "punch": punch,
                "note": "No face found, so the crop follows where the movement is. Drag the box to adjust it."}

    des = []
    for (cx, cy, fw, fh) in filled:
        des.append((xcenter(cx, fw), ycenter(cy, fh)))

    tx = np.array([d[0] for d in des], dtype=np.float64)
    ty = np.array([d[1] for d in des], dtype=np.float64)
    if len(tx) >= 3:                                               # drop one-sample false detections
        tx = np.array([np.median(tx[max(0, i - 1):i + 2]) for i in range(len(tx))])
        ty = np.array([np.median(ty[max(0, i - 1):i + 2]) for i in range(len(ty))])

    st = np.array([s["t"] for s in samples], dtype=np.float64)
    ids_filled = _fill_ids(ids)
    frame_t = np.arange(max(1, int(round(dur * path_fps)))) / path_fps
    n_cam = len(frame_t)
    sample_idx = np.clip(np.searchsorted(st, frame_t), 0, len(st) - 1)
    des_x = np.interp(frame_t, st, tx)
    des_y = np.interp(frame_t, st, ty)
    ids_f = [ids_filled[i] for i in sample_idx]
    hard_cuts = set()
    for s in samples:
        if s["cut"]:
            f0 = int(round(s["t"] * path_fps))
            hard_cuts.update(range(f0, f0 + max(2, int(2.0 * path_fps))))   # snap on the new scene too
    change_points = _change_points(samples, sentences, start, end)
    bounds = (wn / 2, 1 - wn / 2, hn / 2, 1 - hn / 2)
    px, py, moves, cuts = _compose_path(des_x, des_y, ids_f, frame_t, style, change_points,
                                        hard_cuts, bounds, wn, hn)

    static_cx = float(np.median(tx))
    static_cy = float(np.median(ty))
    useful = bool((np.ptp(px) > 0.05 * wn and can_x) or (np.ptp(py) > 0.08 * hn and can_y))
    plan = {**base, "cx": round(static_cx, 4), "cy": round(static_cy, 4), "pans": moves, "cuts": cuts,
            "track_useful": useful, "punch": punch,
            "path": [[round(float(t), 3), round(float(x), 5), round(float(y), 5)]
                     for t, x, y in zip(frame_t, px, py)] if useful else None}
    step = max(1, int(path_fps / 4))
    plan["path_preview"] = [[round(float(frame_t[i]), 2), round(float(px[i]), 4)]
                            for i in range(0, n_cam, step)][:200]
    who = f"{people} people" if people > 1 else "1 person"
    style_name = str(pan_style or "natural").capitalize()
    if useful and people > 1:
        plan["note"] = (f"Found {who}. Long steady shots, cutting to the speaker at the next pause "
                        f"({cuts} cut{'s' if cuts != 1 else ''}, {moves} move{'s' if moves != 1 else ''}; "
                        f"{style_name} pan style).")
    elif useful:
        plan["note"] = (f"Found {who}. The camera holds a steady shot and re-centres deliberately "
                        f"({moves} move{'s' if moves != 1 else ''}; {style_name} pan style).")
    elif people > 1 and can_x:
        plan["note"] = f"Found {who}, all close enough to keep in one steady shot."
    else:
        plan["note"] = f"Found {who}. The crop stays steady on them."
    if pair_ok:
        plan["note"] += " A stacked two-speaker view can also be chosen in the clip editor."
    elif stack_mode and fmt != "vertical":
        plan["note"] = "Stacked view is only available for short vertical videos. " + plan["note"]
    elif stack_mode:
        plan["note"] = ("Both speakers were not visible together, so the stacked view is not available. "
                        + plan["note"])
    return plan

