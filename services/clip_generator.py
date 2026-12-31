"""Renders one clip with FFmpeg: cut -> frame (follow / fixed / manual path / blurred fit) -> subtitles -> MP4."""
import math
from pathlib import Path

from services.framing import window_size
from services.subtitles import build_ass
from services.video_processor import ProcessingError, pick_video_encoder, run_ffmpeg

SIZES = {  # (width, height) by format and quality
    ("vertical", 1080): (1080, 1920), ("vertical", 720): (720, 1280), ("vertical", 480): (480, 854),
    ("landscape", 1080): (1920, 1080), ("landscape", 720): (1280, 720), ("landscape", 480): (854, 480),
}
MAX_SCALED_PIXELS = 30_000_000       # safety limit for the enlarged working frame when following a speaker


def _even(n) -> int:
    return max(2, int(n) // 2 * 2)


def output_size(fmt, quality, src_w, src_h, geo):
    """Pick an output size that is never upscaled from the source.

    A 1280x720 clip cropped to 9:16 only has 405x720 real pixels, so asking for
    1080x1920 would stretch it. We return the largest size the crop (or stack
    pane) can fill without enlarging the picture, keeping the target aspect.
    """
    target_w, target_h = SIZES[(fmt, int(quality))]
    if geo["mode"] == "pad":
        # The whole picture is fitted into the canvas, so cap the canvas at the
        # source size; the blurred background may still stretch, but the picture
        # itself stays at (or below) its real resolution.
        scale = min(target_w / float(src_w), target_h / float(src_h))
        if scale <= 1.0:
            return target_w, target_h
        return _even(target_w / scale), _even(target_h / scale)

    if geo["mode"] == "crop":
        avail_w, avail_h = geo["crop"][0], geo["crop"][1]
    elif geo["mode"] == "track":
        avail_w, avail_h = geo["window"]
    else:                                   # stack: two panes, each half the height
        panes = geo.get("panes") or []
        if len(panes) >= 2:
            avail_w = min(p[0] for p in panes)
            avail_h = 2 * min(p[1] for p in panes)
        else:
            avail_w, avail_h = src_w, src_h

    if avail_w >= target_w and avail_h >= target_h:
        return target_w, target_h
    out_h = min(target_h, _even(avail_h))
    out_w = _even(out_h * target_w / target_h)
    if out_w > avail_w:
        out_w = _even(avail_w)
        out_h = _even(out_w * target_h / target_w)
    return out_w, out_h


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ------------------------------------------------------------------ camera settings
def resolve_camera(cam, settings) -> dict:
    """Combine a clip's camera choices with the global defaults."""
    cam = cam or {}
    mode = cam.get("mode") if cam.get("mode") in ("track", "fixed", "stack", "manual") else settings.get("camera_mode", "track")
    if mode not in ("track", "fixed", "stack", "manual"):
        mode = "track"
    zoom = _clamp(float(cam.get("zoom") or 1.0), 1.0, 4.0)
    keyframes = []
    for key in cam.get("keyframes") or []:
        try:
            kz = key.get("z")
            # A keyframe without its own zoom follows the clip-level zoom, so
            # old saved projects keep working exactly as before.
            kz = None if kz in (None, "") else _clamp(float(kz), 1.0, 4.0)
            keyframes.append((_clamp(float(key["t"]), 0.0, 600.0),
                              _clamp(float(key["cx"]), 0.0, 1.0),
                              _clamp(float(key["cy"]), 0.0, 1.0),
                              kz))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    keyframes.sort(key=lambda k: k[0])
    return {"mode": mode, "zoom": zoom, "cx": cam.get("cx"), "cy": cam.get("cy"),
            "keyframes": keyframes}


def is_manual(cam) -> bool:
    return cam["zoom"] > 1.001 or cam["cx"] is not None or cam["cy"] is not None or bool(cam.get("keyframes"))


def uses_crop(fmt, reframe, cam) -> bool:
    """True when the clip is cut out of the picture (otherwise the whole picture is fitted)."""
    if cam["mode"] == "stack":
        return True
    return True if is_manual(cam) else (fmt == "vertical" and bool(reframe))


def needs_analysis(fmt, reframe, cam) -> bool:
    """True when we must look for the speaker (no manual horizontal position was given)."""
    if cam.get("keyframes") or cam.get("mode") == "manual":
        return False                      # the user's keyframes already define the camera
    return uses_crop(fmt, reframe, cam) and cam["cx"] is None


# ------------------------------------------------------------------ geometry
KEYFRAME_FPS = 30.0       # smoothness of a hand-made camera path


def keyframe_path(keyframes, duration, base_zoom=1.0):
    """Turn hand-placed keyframes into one camera position per frame.

    Each keyframe is (time in clip seconds, centre x, centre y[, zoom]).
    Positions and zoom are eased between keys, so the camera starts and stops
    gently instead of snapping. The first/last position is held before/after
    the outer keys. A keyframe without a zoom uses ``base_zoom``.
    """
    keys = []
    for key in keyframes or []:
        try:
            t, cx, cy = float(key[0]), float(key[1]), float(key[2])
            z = float(key[3]) if len(key) > 3 and key[3] else float(base_zoom)
        except (TypeError, ValueError, IndexError):
            continue
        keys.append((t, cx, cy, _clamp(z, 1.0, 4.0)))
    keys.sort(key=lambda k: k[0])
    if not keys or duration <= 0:
        return []
    if len(keys) == 1:
        return [(0.0, keys[0][1], keys[0][2], keys[0][3])]
    if keys[0][0] > 0:
        keys.insert(0, (0.0, keys[0][1], keys[0][2], keys[0][3]))
    if keys[-1][0] < duration:
        keys.append((duration, keys[-1][1], keys[-1][2], keys[-1][3]))

    out, seg = [], 1
    steps = max(1, int(math.ceil(duration * KEYFRAME_FPS)))
    for i in range(steps + 1):
        t = min(duration, i / KEYFRAME_FPS)
        while seg < len(keys) - 1 and keys[seg][0] <= t:
            seg += 1
        t0, x0, y0, z0 = keys[seg - 1]
        t1, x1, y1, z1 = keys[seg]
        u = 0.0 if t1 <= t0 else (t - t0) / (t1 - t0)
        u = _clamp(u, 0.0, 1.0)
        ease = u * u * (3 - 2 * u)                       # smooth start and stop
        out.append((round(t, 3), x0 + (x1 - x0) * ease, y0 + (y1 - y0) * ease,
                    z0 + (z1 - z0) * ease))
    return out


def plan_geometry(src_w, src_h, fmt, reframe, cam, plan, duration=None, pad="blur"):
    """Decide how the source picture becomes the output picture.

    Returns one of:
      {'mode': 'pad', ...}                      whole picture on a blurred/black background
      {'mode': 'crop', 'crop': (w,h,x,y), ...}  one fixed window
      {'mode': 'track', 'window': (w,h), 'path': [(t,x,y)...], ...}   window that follows the speaker
    """
    plan = plan or {}
    punch = plan.get("punch") or []
    bg = "black" if pad == "black" else "blurred"
    if not uses_crop(fmt, reframe, cam):
        if fmt == "vertical":
            return {"mode": "pad", "punch": punch,
                    "note": f"Full frame kept on a {bg} background (reframing is off)."}
        aspect, target = src_w / src_h, 16 / 9
        if abs(aspect / target - 1) <= 0.08:
            ww, wh = window_size(src_w, src_h, fmt, 1.0)
            ww, wh = _even(ww), _even(wh)
            note = "Full frame kept." if abs(aspect / target - 1) < 0.005 else "Tiny edge trim to reach exactly 16:9."
            return {"mode": "crop", "crop": (ww, wh, _even((src_w - ww) / 2), _even((src_h - wh) / 2)),
                    "punch": punch, "note": note}
        return {"mode": "pad", "punch": punch,
                "note": f"Full frame kept (letterboxed) on a {bg} background to avoid heavy cropping."}

    # When the browser leaves zoom at 1x, use the planner's automatic zoom (consistent face size).
    zoom = cam["zoom"] if cam["zoom"] > 1.001 else float(plan.get("zoom") or cam["zoom"])
    ww, wh = (_even(v) for v in window_size(src_w, src_h, fmt, zoom))
    ww, wh = min(ww, _even(src_w)), min(wh, _even(src_h))
    zoom_txt = f" at {zoom:.2g}× zoom" if zoom > 1.001 else ""
    cy_manual = cam["cy"] is not None

    manual_keys = cam.get("keyframes") or []
    if cam["mode"] == "manual" and manual_keys:
        key_zooms = [k[3] if len(k) > 3 and k[3] else zoom for k in manual_keys]
        # Output size follows the widest crop (lowest zoom) so we never invent
        # pixels; a per-keyframe zoom then acts like a deliberate digital zoom.
        zmin = min(key_zooms + [zoom])
        ww_min, wh_min = (_even(v) for v in window_size(src_w, src_h, fmt, zmin))
        ww_min, wh_min = min(ww_min, _even(src_w)), min(wh_min, _even(src_h))
        if len(manual_keys) == 1 or not duration:
            _, cx, cy, _ = manual_keys[0]
            kz = key_zooms[0]
            ww, wh = (_even(v) for v in window_size(src_w, src_h, fmt, kz))
            ww, wh = min(ww, _even(src_w)), min(wh, _even(src_h))
            X = _clamp(cx * src_w - ww / 2, 0, src_w - ww) // 2 * 2
            Y = _clamp(cy * src_h - wh / 2, 0, src_h - wh) // 2 * 2
            key_zoom_txt = f" at {kz:.2g}× zoom" if kz > 1.001 else ""
            return {"mode": "crop", "crop": (int(ww), int(wh), int(X), int(Y)), "punch": punch,
                    "note": f"Manual crop placed at your keyframe{key_zoom_txt}."}
        path = []
        for t, cx, cy, kz in keyframe_path(manual_keys, duration, base_zoom=zoom):
            ww, wh = (_even(v) for v in window_size(src_w, src_h, fmt, kz))
            ww, wh = min(ww, _even(src_w)), min(wh, _even(src_h))
            X = _clamp(cx * src_w - ww / 2, 0, src_w - ww)
            Y = _clamp(cy * src_h - wh / 2, 0, src_h - wh)
            path.append((t, X, Y, int(ww), int(wh)))
        zoom_changes = max(key_zooms) - min(key_zooms) > 0.001
        return {"mode": "track", "window": (ww_min, wh_min), "path": path, "punch": punch,
                "note": f"Manual camera path with {len(manual_keys)} keyframe"
                        f"{'s' if len(manual_keys) != 1 else ''}"
                        f"{', zoom changes' if zoom_changes else zoom_txt}."}

    if cam["mode"] == "stack" and plan.get("stack"):
        panes = []
        for pane in plan["stack"][:2]:
            pw = _even(pane["w"] * src_w / zoom)
            ph = _even(pane["h"] * src_h / zoom)
            pw, ph = min(pw, _even(src_w)), min(ph, _even(src_h))
            X = _clamp(pane["x"] * src_w + (pane["w"] * src_w - pw) / 2, 0, src_w - pw)
            Y = _clamp(pane["y"] * src_h + (pane["h"] * src_h - ph) / 2, 0, src_h - ph)
            panes.append((int(pw), int(ph), _even(X), _even(Y)))
        if len(panes) == 2:
            return {"mode": "stack", "panes": panes, "punch": [],
                    "note": "Stacked view: both speakers shown, one above the other, with no camera movement." + zoom_txt}

    if cam["mode"] in ("track", "stack") and cam["cx"] is None and plan.get("path"):
        path = []
        for t, x, y in plan["path"]:
            X = _clamp(x * src_w - ww / 2, 0, src_w - ww)
            cy = cam["cy"] if cy_manual else y
            Y = _clamp(cy * src_h - wh / 2, 0, src_h - wh)
            path.append((t, X, Y))
        return {"mode": "track", "window": (ww, wh), "path": path, "punch": punch,
                "note": plan.get("note", "") + zoom_txt}

    cx = cam["cx"] if cam["cx"] is not None else plan.get("cx", 0.5)
    cy = cam["cy"] if cy_manual else plan.get("cy", 0.5)
    X = _clamp(cx * src_w - ww / 2, 0, src_w - ww) // 2 * 2
    Y = _clamp(cy * src_h - wh / 2, 0, src_h - wh) // 2 * 2
    if cam["cx"] is not None or cy_manual:
        note = f"Cropped to your chosen position{zoom_txt}."
    elif cam["mode"] == "fixed":
        note = "Fixed crop placed on the speaker's usual position" + zoom_txt + "."
    else:
        note = (plan.get("note") or "Cropped.") + zoom_txt
    return {"mode": "crop", "crop": (int(ww), int(wh), int(X), int(Y)), "punch": punch, "note": note}


# ------------------------------------------------------------------ FFmpeg filter graphs
def _punch_expression(punch, fps):
    """Slow in/out zoom terms summed into a zoompan expression."""
    terms = []
    for t0, t1, strength in punch:
        ramp = 0.35
        terms.append(f"{float(strength):.3f}*max(0,min(1,(on/{fps:g}-{float(t0):.3f})/{ramp}))"
                     f"*max(0,min(1,({float(t1):.3f}-on/{fps:g})/{ramp}))")
    return "1+" + "+".join(terms) if terms else "1"


def build_filter(geo, out_w, out_h, subs_file, src_fps, src_w, src_h, work_dir, clip_index, pad="blur",
                 facecam=False):
    fps_num = float(src_fps or 30.0)
    if fps_num > 30.5:
        fps_num = 30.0
    fps = "fps=30," if src_fps and src_fps > 30.5 else ""
    if geo["mode"] == "crop":
        w, h, x, y = geo["crop"]
        chain = f"[0:v]{fps}crop={w}:{h}:{x}:{y},scale={out_w}:{out_h}:flags=lanczos,setsar=1[v0]"
    elif geo["mode"] == "stack":
        h2 = out_h // 2
        panes = geo["panes"][:2]
        parts = [f"[0:v]{fps}split=2[sa][sb]"]
        for label, (w, h, x, y) in zip(("sa", "sb"), panes):
            parts.append(f"[{label}]crop={w}:{h}:{x}:{y},scale={out_w}:{h2}:flags=lanczos[p{label[1]}]")
        parts.append("[pa][pb]vstack=inputs=2,setsar=1[v0]")
        chain = ";".join(parts)
    elif geo["mode"] == "track":
        ww, wh = geo["window"]
        path = geo["path"]
        pts = []
        for point in path:                              # (time, x, y[, window w, window h])
            if len(point) >= 5:
                t, X, Y, w, h = point
            else:
                t, X, Y = point
                w, h = ww, wh
            pts.append((float(t), float(X), float(Y), max(2, int(w)), max(2, int(h))))
        rx0 = int(min(p[1] for p in pts)) // 2 * 2
        ry0 = int(min(p[2] for p in pts)) // 2 * 2
        rw = _even(min(src_w - rx0, math.ceil(max(p[1] + p[3] for p in pts)) + 1 - rx0))
        rh = _even(min(src_h - ry0, math.ceil(max(p[2] + p[4] for p in pts)) + 1 - ry0))
        s = min(out_w / ww, out_h / wh, math.sqrt(MAX_SCALED_PIXELS / (rw * rh)))  # 1 source pixel ~ 1 output pixel
        sw, sh = max(_even(math.ceil(rw * s)), 2), max(_even(math.ceil(rh * s)), 2)
        lines, prev = [], None
        first_w, first_h = None, None
        for t, X, Y, w, h in pts:                       # one camera position (and zoom) per frame
            cw = _clamp(_even(round(w * s)), 2, sw)
            ch = _clamp(_even(round(h * s)), 2, sh)
            px = _clamp(int(round((X - rx0) * s)), 0, max(0, sw - cw))
            py = _clamp(int(round((Y - ry0) * s)), 0, max(0, sh - ch))
            if first_w is None:
                first_w, first_h = cw, ch
            if (px, py, cw, ch) != prev:
                lines.append(f"{t:.3f} crop@cam w {cw}, crop@cam h {ch}, crop@cam x {px}, crop@cam y {py};")
                prev = (px, py, cw, ch)
        cmd_file = f"cam_{clip_index}.txt"
        (Path(work_dir) / cmd_file).write_text("\n".join(lines) + "\n", encoding="utf-8")
        chain = (f"[0:v]{fps}crop={rw}:{rh}:{rx0}:{ry0},scale={sw}:{sh}:flags=bicubic,sendcmd=f={cmd_file},"
                 f"crop@cam={first_w or _even(round(ww * s))}:{first_h or _even(round(wh * s))}:0:0:exact=1,"
                 f"scale={out_w}:{out_h}:flags=lanczos,setsar=1[v0]")
    else:                                                                   # pad: background fill
        if pad == "black":
            chain = (f"[0:v]{fps}scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                     f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1[v0]")
        else:
            chain = (f"[0:v]{fps}split=2[a][b];"
                     f"[a]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},boxblur=25:5[bg];"
                     f"[b]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
                     f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v0]")
    tail = "v0"
    punch = geo.get("punch") or []
    if punch:
        expr = _punch_expression(punch, fps_num)
        chain += (f";[v0]zoompan=z='{expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
                  f"s={out_w}x{out_h}:fps={fps_num:g}[vp]")
        tail = "vp"
    if facecam:
        # Commentary studio facecam (second input): picture-in-picture in the bottom-right corner.
        fw = max(2, int(out_w * 0.28) // 2 * 2)
        chain += f";[1:v]scale={fw}:-2[fc];[{tail}][fc]overlay=W-w-16:H-h-16:shortest=0[vf]"
        tail = "vf"
    chain += f";[{tail}]ass={subs_file}[v]" if subs_file else f";[{tail}]null[v]"
    return chain


def _codec_args(encoder, crf):
    """H.264 arguments for the chosen encoder. CRF numbers are reused as quality levels."""
    crf = int(crf)
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", str(crf)]
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp",
                "-qp_i", str(crf), "-qp_p", str(crf)]
    if encoder == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-q:v", str(max(1, min(100, 100 - crf * 2)))]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf)]


def render_clip(video_path, meta, clip, fmt, settings, words, work_dir, out_path, metadata, on_progress=None, plan=None,
                commentary=None, subtitle_words=None):
    """Render one clip. `clip` = {index, start, end, camera, sub_style, pad_style}. Returns an info dict.

    ``commentary`` is an optional Commentary studio recording ({kind, path, duck}):
    a voiceover is mixed over the source audio (which is lowered while it plays),
    a facecam is mixed in as a picture-in-picture in the bottom-right corner.
    ``subtitle_words`` (optional) replaces the source transcript for captions. The
    words must already be timed from 0 (used by Auto Create for voice captions).
    """
    work_dir = Path(work_dir)
    start, end = float(clip["start"]), float(clip["end"])
    dur = end - start
    cam = resolve_camera(clip.get("camera"), settings)
    pad = clip.get("pad_style") or settings.get("pad_style") or "blur"
    geo = plan_geometry(meta["width"], meta["height"], fmt, settings["reframe"], cam, plan, duration=dur, pad=pad)
    out_w, out_h = output_size(fmt, settings["quality"], meta["width"], meta["height"], geo)

    subs_file, sub_lines = None, 0
    sub_source = subtitle_words if subtitle_words is not None else words
    sub_start, sub_end = (0.0, dur) if subtitle_words is not None else (start, end)
    if settings["subtitles"] and sub_source:
        ass, sub_lines = build_ass(sub_source, sub_start, sub_end, clip.get("sub_style") or settings["sub_style"],
                                   fmt == "vertical", out_w, out_h)
        if sub_lines:
            subs_file = f"subs_{clip['index']}.ass"
            (work_dir / subs_file).write_text(ass, encoding="utf-8")

    # Commentary studio recording (if any): voiceover audio, facecam video + audio.
    rec_path = None
    rec_kind = ""
    duck = 0.35
    if isinstance(commentary, dict) and commentary.get("path"):
        candidate = Path(commentary["path"])
        if candidate.is_file():
            rec_path, rec_kind = candidate, ("face" if commentary.get("kind") == "face" else "voice")
            try:
                duck = _clamp(float(commentary.get("duck", 0.35)), 0.0, 1.0)
            except (TypeError, ValueError):
                duck = 0.35
    has_src_audio = bool(meta.get("has_audio", True))

    graph = build_filter(geo, out_w, out_h, subs_file, meta.get("fps"), meta["width"], meta["height"],
                         work_dir, clip["index"], pad=pad, facecam=(rec_kind == "face"))
    if rec_path:
        trim = f"atrim=0:{dur:.3f},asetpts=PTS-STARTPTS"
        graph += f";[1:a]{trim},volume=1.0,apad,atrim=0:{dur:.3f}[cv]"
        if has_src_audio:
            graph += (f";[0:a]volume={duck:.2f},apad,atrim=0:{dur:.3f}[oa]"
                      f";[oa][cv]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[aout]")
        else:
            graph += ";[cv]alimiter=limit=0.95[aout]"
    crf = {1080: "20", 720: "22", 480: "24"}.get(settings["quality"], "22")

    def compose(encoder):
        args = ["-ss", f"{start:.2f}", "-i", str(video_path)]
        if rec_path:
            args += ["-i", str(rec_path)]
        args += ["-t", f"{dur:.2f}", "-filter_complex", graph,
                 "-map", "[v]", "-map", "[aout]" if rec_path else "0:a:0?"]
        if settings["audio_enhance"] and not rec_path:
            args += ["-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11"]
        args += _codec_args(encoder, crf)
        args += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                 "-movflags", "+faststart"]
        for k, v in metadata.items():
            args += ["-metadata", f"{k}={v}"]
        args.append(str(out_path))
        return args

    encoder = pick_video_encoder()
    used_encoder = encoder
    try:
        run_ffmpeg(compose(encoder), dur, on_progress=on_progress, cwd=str(work_dir))
    except ProcessingError as exc:
        if encoder == "libx264":
            raise
        # A driver can accept the test encode but fail on the real filter graph.
        # Retry once in software so the clip still finishes.
        print(f"[render] {encoder} failed ({exc}); retrying with libx264")
        Path(out_path).unlink(missing_ok=True)
        run_ffmpeg(compose("libx264"), dur, on_progress=on_progress, cwd=str(work_dir))
        used_encoder = "libx264"
    return {"geometry_note": geo["note"], "geometry_mode": geo["mode"], "subtitle_lines": sub_lines,
            "width": out_w, "height": out_h, "encoder": used_encoder,
            "commentary": rec_kind if rec_path else ""}
