"""ClipForge self-test.  Run:  python selftest.py        (add --speech to also test the speech model)

It checks your installation and runs the whole video pipeline on a small test video it creates itself.
Nothing is uploaded anywhere. All temporary files are deleted at the end.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
results = []


def check(name, func):
    start = time.time()
    try:
        detail = func()
        results.append((True, name, detail or "", time.time() - start))
        print(f"  PASS  {name}" + (f"  ({detail})" if detail else ""))
        return True
    except Exception as exc:
        results.append((False, name, str(exc), time.time() - start))
        print(f"  FAIL  {name}\n        -> {exc}")
        return False


def main():
    print("\nClipForge self-test\n" + "-" * 40)
    from services.system_check import run_system_check
    from services import video_processor as vp

    rep = {}

    def sys_check():
        rep.update(run_system_check())
        if rep["problems"]:
            raise RuntimeError(" | ".join(rep["problems"]))
        return f"Python {rep['python']}, {rep['free_gb']} GB free"
    check("Installation (Python, packages, FFmpeg, face file)", sys_check)

    def libass():
        out = subprocess.run([rep["ffmpeg"]["ffmpeg_path"], "-hide_banner", "-filters"], capture_output=True,
                             text=True).stdout
        if " ass " not in out:
            raise RuntimeError("This FFmpeg has no subtitle support. Install the 'release essentials' build from gyan.dev.")
    if rep.get("ffmpeg", {}).get("ok"):
        check("FFmpeg subtitle support", libass)
    else:
        print("  ----  Stopping: fix the problems above first, then run this test again.")
        return finish()

    tmp = Path(tempfile.mkdtemp(prefix="clipforge_test_"))
    ffmpeg = rep["ffmpeg"]["ffmpeg_path"]
    video = tmp / "test.mp4"

    def make_video():
        subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=30",
                        "-f", "lavfi", "-i", "sine=frequency=300:duration=30", "-c:v", "libx264", "-preset", "ultrafast",
                        "-c:a", "aac", "-shortest", str(video)], check=True, capture_output=True)
        return f"{video.stat().st_size // 1024} KB"
    if not check("Create a 30-second test video", make_video):
        return finish(tmp)

    holder = {}

    def probe():
        holder["meta"] = vp.probe_video(video)
        m = holder["meta"]
        return f"{m['width']}x{m['height']}, {m['duration']:.0f}s"
    check("Read video information", probe)

    def audio():
        holder["wav"] = vp.extract_audio(video, tmp / "audio.wav", holder["meta"]["duration"])
        from services.audio_analyzer import analyze_audio
        holder["audio"] = analyze_audio(holder["wav"])
        return f"{len(holder['audio']['db'])} audio measurements"
    check("Extract and analyze audio", audio)

    def highlights():
        from services.highlight_detector import detect_highlights
        sents = [{"start": 1 + k * 4.0, "end": 4.2 + k * 4.0, "text": f"This is test sentence number {k} about something.",
                  "words": 8, "terminal": True, "question": k % 3 == 0} for k in range(7)]
        out = detect_highlights(sents, holder["audio"], None, 30, {"min": 8, "max": 15, "count": 2})
        if not out["candidates"]:
            raise RuntimeError("No clips were suggested for the test video.")
        for c in out["candidates"]:
            if c["duration"] < 8 - 0.75 or c["duration"] > 15 + 0.75:
                raise RuntimeError(f"Clip {c['rank']} is {c['duration']}s, outside the 8-15s setting.")
            if not c["reasons"]:
                raise RuntimeError(f"Clip {c['rank']} has no explanation.")
            if "visual" in " ".join(c["reasons"]).lower():
                raise RuntimeError(f"Clip {c['rank']} still mentions visual scoring: {c['reasons']}")
        holder["sents"] = sents
        return f"{len(out['candidates'])} clips suggested, all within duration"
    check("Find highlights", highlights)

    def detector():
        import numpy as np
        from services.framing import get_finder
        finder = get_finder()
        if finder.backend == "none":
            raise RuntimeError("No face detector could be loaded. Check the 'models' folder is complete.")
        finder.find(np.zeros((360, 640, 3), dtype=np.uint8))
        return "neural network" if finder.backend == "dnn" else "basic fallback detector"
    check("Face detector", detector)

    def framing():
        from services.framing import plan_framing
        r = plan_framing(video, 2, 12, 1280, 720, "vertical", sample_fps=2.0)
        return r["note"][:60]
    check("Speaker finding and camera planning", framing)

    def render(fmt, size):
        def run():
            from services.clip_generator import render_clip
            words = [{"start": 1 + i * 0.4, "end": 1.35 + i * 0.4, "word": " word%d" % i} for i in range(20)]
            out = tmp / f"{fmt}.mp4"
            settings = {"quality": 720, "reframe": True, "subtitles": True, "sub_style": "bold", "audio_enhance": True}
            render_clip(video, holder["meta"], {"index": 1, "start": 0, "end": 8, "crop_x": 0.5}, fmt, settings, words, tmp, out,
                        {"title": "test"})
            probe_out = subprocess.run([rep["ffmpeg"]["ffprobe_path"], "-v", "error", "-select_streams", "v:0",
                                        "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
                                       capture_output=True, text=True).stdout.strip()
            if probe_out != size:
                raise RuntimeError(f"Expected {size} but got {probe_out}")
            return f"{size}, {out.stat().st_size // 1024} KB"
        return run
    # A 1280x720 source cropped to 9:16 only has 404x720 real pixels; the
    # renderer must not upscale that crop to 720x1280.
    check("Render a vertical 9:16 clip without upscaling", render("vertical", "404,720"))
    check("Render a landscape 16:9 clip with subtitles", render("landscape", "1280,720"))

    def tracking():
        from services.clip_generator import render_clip
        path = [[i / 25, 0.3 + 0.4 * i / 150, 0.5] for i in range(150)]          # camera glides left -> right
        plan = {"cx": 0.5, "cy": 0.5, "path": path, "track_useful": True, "note": "test"}
        out = tmp / "track.mp4"
        settings = {"quality": 720, "reframe": True, "subtitles": False, "sub_style": "clean", "audio_enhance": False,
                    "camera_mode": "track"}
        info = render_clip(video, holder["meta"], {"index": 3, "start": 0, "end": 6, "camera": {"mode": "track", "zoom": 1.3, "cx": None, "cy": 0.5}},
                           "vertical", settings, [], tmp, out, {}, plan=plan)
        if info["geometry_mode"] != "track":
            raise RuntimeError("The moving-camera mode was not used.")
        return "smooth camera + zoom OK"
    check("Render with a moving camera and zoom", tracking)

    def manual_pan():
        from services.clip_generator import render_clip
        out = tmp / "manual_pan.mp4"
        settings = {"quality": 720, "reframe": True, "subtitles": False, "sub_style": "clean", "audio_enhance": False,
                    "camera_mode": "track"}
        camera = {"mode": "manual", "zoom": 1.2, "cx": None, "cy": None,
                  "keyframes": [{"t": 0, "cx": 0.2, "cy": 0.5},
                                {"t": 3, "cx": 0.5, "cy": 0.5},
                                {"t": 5.8, "cx": 0.8, "cy": 0.5}]}
        info = render_clip(video, holder["meta"], {"index": 4, "start": 0, "end": 6, "camera": camera},
                           "vertical", settings, [], tmp, out, {})
        if info["geometry_mode"] != "track" or "Manual camera path" not in info["geometry_note"]:
            raise RuntimeError(f"The manual keyframe path was not used ({info['geometry_note']}).")
        return "manual keyframe pan OK"
    check("Render a manual keyframe pan", manual_pan)

    def pad_background(style):
        from services.clip_generator import render_clip
        import cv2
        out = tmp / f"pad_{style}.mp4"
        settings = {"quality": 720, "reframe": False, "subtitles": False, "sub_style": "clean",
                    "audio_enhance": False, "camera_mode": "track", "pad_style": style}
        info = render_clip(video, holder["meta"], {"index": 6, "start": 0, "end": 4},
                           "vertical", settings, [], tmp, out, {})
        if info["geometry_mode"] != "pad" or style not in info["geometry_note"]:
            raise RuntimeError(f"The {style} background was not used ({info['geometry_note']}).")
        cap = cv2.VideoCapture(str(out))
        cap.set(cv2.CAP_PROP_POS_FRAMES, 25)
        ok, frame = cap.read()
        cap.release()
        if not ok:
            raise RuntimeError("Could not read the rendered clip.")
        top = int(frame[3, frame.shape[1] // 2].max())
        if style == "black" and top > 12:
            raise RuntimeError(f"The top bar is not black (pixel {top}).")
        if style == "blur" and top < 20:
            raise RuntimeError(f"The blurred background looks empty (pixel {top}).")
        return f"top-bar pixel {top}, 720x1280"
    check("Fit the whole video on a black background", lambda: pad_background("black"))
    check("Fit the whole video on a blurred background", lambda: pad_background("blur"))

    def render_manifest():
        import config
        import app as app_module
        saved = (config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR)
        up, out, work = tmp / "manifest_uploads", tmp / "manifest_outputs", tmp / "manifest_work"
        for folder in (up, out, work):
            folder.mkdir()
        upload_id = "a" * 32
        (up / f"{upload_id}.mp4").write_bytes(b"0")
        config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR = up, out, work
        try:
            client = app_module.app.test_client()
            folder = out / upload_id
            folder.mkdir()
            names = [f"clip{i}_0-10_{i:06x}.mp4" for i in (1, 2, 3)]
            for name in names:
                (folder / name).write_bytes(b"x")
            fresh = "clip4_0-10_000004.mp4"               # could be a render that is still being written
            (folder / fresh).write_bytes(b"x")
            old = time.time() - 3600
            os.utime(folder / names[2], (old, old))       # an old file no clip card uses

            url = f"/api/uploads/{upload_id}/renders"
            r = client.post(url, json={"formats": {"vertical": [names[0], names[1]], "landscape": []}})
            data = r.get_json()
            if (r.status_code != 200 or data["rendered_clips"] != 2 or names[2] not in data["removed"]
                    or (folder / names[2]).exists() or not (folder / fresh).is_file()):
                raise RuntimeError(f"old orphan was not pruned, or the fresh file was removed: {r.status_code} {data}")

            r = client.post(url, json={"formats": {"vertical": [names[0]], "landscape": [names[1]]}})
            data = r.get_json()
            if data["rendered_clips"] != 2 or data["removed"] or not (folder / names[1]).is_file():
                raise RuntimeError(f"a file used by the other format was removed: {data}")

            r = client.post(url, json={"formats": {"vertical": [names[0]], "landscape": []}})
            data = r.get_json()
            if data["rendered_clips"] != 1 or data["removed"] != [names[1]] or (folder / names[1]).exists():
                raise RuntimeError(f"superseded file was not pruned: {data}")

            listed = client.get("/api/uploads").get_json()["uploads"]
            if not listed or listed[0]["rendered_clips"] != 1:
                raise RuntimeError(f"recent badge count does not use the manifest: {listed}")

            ghost = "clip9_0-10_abcdef.mp4"
            r = client.post(url, json={"formats": {"vertical": [names[0], ghost], "landscape": []}})
            if r.get_json()["rendered_clips"] != 1 or ghost in app_module.load_render_manifest(upload_id)["formats"]["vertical"]:
                raise RuntimeError("a missing file was written to the manifest")
            if client.post(url, json={"formats": {"vertical": ["../evil.mp4"], "landscape": []}}).status_code != 400:
                raise RuntimeError("an invalid clip filename was accepted")

            guard = "clip5_0-10_000005.mp4"              # old, unused, but a job for this upload is still active
            (folder / guard).write_bytes(b"x")
            os.utime(folder / guard, (old, old))
            busy = app_module.jobs.create_job(upload_id, {}, kind="render")
            same = {"formats": {"vertical": [names[0]], "landscape": []}}
            if client.post(url, json=same).get_json()["removed"] or not (folder / guard).is_file():
                raise RuntimeError("a file was pruned while a job for the upload was active")
            app_module.jobs.update(busy["id"], status="failed")
            if client.post(url, json=same).get_json()["removed"] != [guard] or (folder / guard).exists():
                raise RuntimeError("the unused file was not pruned after the job stopped")

            token = "b" * 32
            job = app_module.jobs.create_job(upload_id, {}, kind="render", client_token=token)
            found = client.get(f"/api/jobs/by-token/{token}").get_json()
            if not found.get("ok") or found["job"]["id"] != job["id"] or "client_token" in found["job"]:
                raise RuntimeError("job lookup by request token failed")
            return "prune, shared formats, badge count, token lookup OK"
        finally:
            config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR = saved
    check("Render manifest accounting", render_manifest)

    if "--speech" in sys.argv:
        def speech():
            from services.transcription import transcribe
            r = transcribe(holder["wav"], holder["meta"]["duration"], model_name="tiny")
            return f"model loaded, language guess: {r['language']}"
        print("  (downloading the speech model the first time can take a few minutes)")
        check("Speech recognition model", speech)
    else:
        print("  ----  Speech model not tested. Run: python selftest.py --speech")
    finish(tmp)


def finish(tmp=None):
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    failed = [r for r in results if not r[0]]
    print("-" * 40)
    if failed:
        print(f"{len(failed)} check(s) FAILED. Copy the lines above and send them to get help.")
        sys.exit(1)
    print("Everything works. You are ready to use ClipForge!")


if __name__ == "__main__":
    main()
