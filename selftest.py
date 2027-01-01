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

    def discover_cc():
        import config
        import app as app_module
        from services import attribution, youtube_auth, youtube_discover as yd

        def video(vid, views, lic="creativeCommon", dur="PT5M", live="none", title=None):
            return {
                "id": vid,
                "snippet": {"title": title or "Northern Lights Timelapse", "channelTitle": "Aurora Films",
                            "liveBroadcastContent": live, "publishedAt": "2026-01-02T00:00:00Z",
                            "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/x/hq.jpg"}}},
                "statistics": {"viewCount": str(views), "likeCount": "12", "commentCount": "3"},
                # Real API shape: the licence lives in status.license, not contentDetails.
                "contentDetails": {"duration": dur, "caption": "true"},
                "status": {"privacyStatus": "public", "embeddable": True, "license": lic},
            }

        good_hi = video("abcdefghijk", 2_500_000, dur="PT8M")
        cartoon = video("zzzzzzzzzzz", 900_000, title="Funny Cartoon Adventures")
        good_lo = video("bcdefghijkl", 150_000, dur="PT45S")
        standard = video("cdefghijklm", 9_000_000, lic="youtube")
        low = video("ddefghijklm", 50_000)
        live = video("eefghijklmn", 4_000_000, live="live")
        calls = []

        def fake_api(resource, params):
            calls.append((resource, dict(params)))
            if resource == "search":
                return {"items": [{"id": {"videoId": v}} for v in
                                  ("abcdefghijk", "bcdefghijkl", "cdefghijklm", "ddefghijklm", "eefghijklmn")]}
            if resource == "videos":
                return {"items": [standard, low, good_lo, live, good_hi]}
            if resource == "channels":
                return {"items": []}
            raise AssertionError("unexpected resource " + resource)

        saved = (yd.auth_mode, yd._api_get, config.YOUTUBE_API_KEY,
                 youtube_auth._load_token, youtube_auth._refresh, youtube_auth._api_request)
        yd.auth_mode, yd._api_get, config.YOUTUBE_API_KEY = (lambda: "api_key"), fake_api, "test-key"
        yd.clear_cache()
        try:
            # Filtering: only Creative Commons, public and non-live videos above the view floor.
            if yd.normalize_video(standard) is not None or yd.normalize_video(low) is not None:
                raise RuntimeError("a standard-licence or low-view video passed the filter")
            if yd.normalize_video(live) is not None:
                raise RuntimeError("a live broadcast passed the filter")
            good_item = yd.normalize_video(good_hi)
            if good_item is None or good_item.get("risk") != "No warning found (not verified)":
                raise RuntimeError(f"a normal CC video should be labelled 'No warning found (not verified)': {good_item and good_item.get('risk')}")
            cart_item = yd.normalize_video(cartoon)
            if cart_item is None or cart_item.get("risk") != "High risk" or "cartoon" not in (cart_item.get("risk_reason") or ""):
                raise RuntimeError(f"cartoon was not flagged as High risk: {cart_item and cart_item.get('risk')}")
            clip = video("yyyyyyyyyyy", 400_000, title="A Clip in the Park")
            clip_item = yd.normalize_video(clip)
            if clip_item is None or clip_item.get("risk") != "Check carefully":
                raise RuntimeError(f"a clip title should be Check carefully: {clip_item and clip_item.get('risk')}")
            promo = video("ppppppppppp", 400_000, title="Acme Product Promo")
            promo_item = yd.normalize_video(promo)
            if promo_item is None or promo_item.get("risk") != "Check carefully" or "advert/promo" not in (promo_item.get("risk_reason") or ""):
                raise RuntimeError(f"promo was not flagged as Check carefully: {promo_item and promo_item.get('risk')} {promo_item and promo_item.get('risk_reason')}")
            if yd._iso_duration_seconds("PT1H2M3S") != 3723 or yd._iso_duration_seconds("PT45S") != 45:
                raise RuntimeError("ISO-8601 duration parsing is wrong")

            result = yd.search("aurora", 100_000, "any", "medium", 10)
            items = result["items"]
            if [x["video_id"] for x in items] != ["abcdefghijk", "bcdefghijkl"] or result["count"] != 2:
                raise RuntimeError(f"wrong CC results or order: {[x['video_id'] for x in items]}")
            if items[0]["view_label"] != "2.5M views" or not items[0]["has_captions"] or items[0]["duration_seconds"] != 480:
                raise RuntimeError(f"view/duration labels are wrong: {items[0]}")
            search_params = calls[0][1]
            if (calls[0][0] != "search" or search_params.get("videoLicense") != "creativeCommon"
                    or search_params.get("order") != "viewCount" or search_params.get("type") != "video"
                    or search_params.get("videoDuration") != "medium" or "publishedAfter" in search_params):
                raise RuntimeError(f"search uses the wrong filters: {search_params}")
            if calls[1][0] != "videos" or "contentDetails" not in calls[1][1]["part"]:
                raise RuntimeError("videos.list did not request licence/content details")
            item = items[0]
            for needle in ("By Aurora Films", "2.5M views", "Creative Commons", "https://www.youtube.com/watch?v=abcdefghijk", "#CreativeCommons"):
                if needle not in item["caption"]:
                    raise RuntimeError(f"caption is missing {needle!r}: {item['caption']}")
            for needle in ("Aurora Films", "Creative Commons Attribution", "can be changed", "Disclaimer", "#CreativeCommons"):
                if needle not in item["description"]:
                    raise RuntimeError(f"description is missing {needle!r}: {item['description']}")
            if "#Shorts" not in item["hashtags"]:
                raise RuntimeError("hashtag suggestions are incomplete")

            # A second identical search is served from cache (no extra API quota).
            before = len(calls)
            again = yd.search("aurora", 100_000, "any", "medium", 10)
            if len(calls) != before or again["items"][0]["video_id"] != "abcdefghijk":
                raise RuntimeError("repeated search was not served from cache")

            # The license marker is carried into attribution/description only when it is exactly creativeCommon.
            cc_attr = attribution.clean_attribution({"creator": "Aurora Films", "title": "Northern Lights Timelapse",
                                                     "source_url": "https://youtu.be/abcdefghijk", "license": "creativeCommon"})
            if cc_attr["license"] != "creativeCommon" or cc_attr["source_url"] != "https://www.youtube.com/watch?v=abcdefghijk":
                raise RuntimeError(f"CC attribution was not cleaned correctly: {cc_attr}")
            if attribution.clean_attribution({**cc_attr, "license": "standard"})["license"] != "":
                raise RuntimeError("an unknown licence value was accepted")
            text = attribution.build_description(cc_attr)
            for needle in ("License: Creative Commons Attribution", "can be changed", "Disclaimer", "Aurora Films"):
                if needle not in text:
                    raise RuntimeError(f"CC description is missing {needle!r}: {text}")
            if "Creative Commons Attribution" in attribution.build_description({**cc_attr, "license": ""}):
                raise RuntimeError("a normal video was labelled Creative Commons")
            # Recent videos remember the licence marker so regenerated clips keep the wording.
            recent = app_module.upload_entry("f" * 32, tmp / "not-on-disk.mp4",
                                             {"creator": "Aurora Films", "license": "creativeCommon"})
            if recent.get("license") != "creativeCommon":
                raise RuntimeError(f"the licence marker was lost from recent videos: {recent}")

            # The read-only endpoint uses the same filters and reports bad input clearly.
            client = app_module.app.test_client()
            r = client.get("/api/discover?q=aurora&min_views=100000&window=any&duration=medium&max_results=10")
            data = r.get_json()
            if r.status_code != 200 or not data.get("ok") or data["count"] != 2:
                raise RuntimeError(f"/api/discover returned the wrong result: {r.status_code} {data}")
            if len(calls) != before:
                raise RuntimeError("/api/discover bypassed the search cache")
            bad = client.get("/api/discover?min_views=abc")
            if bad.status_code != 400 or bad.get_json().get("ok"):
                raise RuntimeError("invalid minimum views was not rejected")

            # Server-side permission gate: no download starts without the checkbox, even for a CC source.
            r = client.post("/api/youtube/fetch", json={
                "url": "https://www.youtube.com/watch?v=abcdefghijk", "format": "vertical",
                "settings": {}, "attribution": {"creator": "Aurora Films", "title": "Northern Lights Timelapse",
                                                 "source_url": "https://www.youtube.com/watch?v=abcdefghijk",
                                                 "license": "creativeCommon", "permission": False}})
            data = r.get_json()
            if r.status_code != 400 or "permission" not in str(data.get("error", "")).lower():
                raise RuntimeError(f"a download without permission was not blocked: {r.status_code} {data}")
            if any(j.get("kind") == "download" for j in list(app_module.jobs._JOBS.values())):
                raise RuntimeError("a download job was created without permission")

            # OAuth read path: the bearer token stays in the header, never in the URL.
            seen = {}

            def fake_request(url, token, payload=None, timeout=30, method=None):
                seen["url"], seen["token"] = url, token
                return {"items": []}
            youtube_auth._load_token = lambda: {"access_token": "secret-access", "refresh_token": "r"}
            youtube_auth._refresh = lambda token, force=False: token
            youtube_auth._api_request = fake_request
            got = youtube_auth.api_get("search", {"part": "snippet", "videoLicense": "creativeCommon"})
            if got != {"items": []} or "secret-access" in seen["url"] or seen["token"].get("access_token") != "secret-access":
                raise RuntimeError(f"OAuth API helper used the token incorrectly: {seen}")
            if "videoLicense=creativeCommon" not in seen["url"] or not seen["url"].startswith("https://www.googleapis.com/youtube/v3/search?"):
                raise RuntimeError(f"OAuth API helper built the wrong URL: {seen['url']}")
            return "CC filter, view floor, caption/description, cache, endpoint, permission gate, OAuth helper OK"
        finally:
            (yd.auth_mode, yd._api_get, config.YOUTUBE_API_KEY,
             youtube_auth._load_token, youtube_auth._refresh, youtube_auth._api_request) = saved
            yd.clear_cache()
    check("Creative Commons discovery and licence text", discover_cc)

    def views_tools():
        import datetime as dt
        import config
        import app as app_module
        from services import commentary, views_engine as ve, youtube_auth, youtube_discover as yd

        saved_dirs = (config.VIEWS_DIR, config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR)
        config.VIEWS_DIR, config.UPLOAD_DIR = tmp / "views", tmp / "uploads"
        config.OUTPUT_DIR, config.WORK_DIR = tmp / "outputs", tmp / "work"
        for folder in (config.VIEWS_DIR, config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR):
            folder.mkdir(parents=True, exist_ok=True)
        saved_mon = (ve._today, youtube_auth.status, youtube_auth.api_get, youtube_auth.analytics_get)
        saved_jobs = (app_module.jobs.create_job, app_module.jobs.start)
        uid = "a" * 32

        def iso(ts):
            return dt.datetime.fromtimestamp(ts, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

        try:
            # ----- Rising clips: a fresh small-channel video beats an old giant.
            import time as _time
            now = _time.time()
            old = ve.rising_metrics({"view_count": 2_000_000, "published_at": iso(now - 3 * 365 * 86400)},
                                    {"subscriber_count": 50_000}, now)
            fresh = ve.rising_metrics({"view_count": 80_000, "published_at": iso(now - 2 * 86400)},
                                      {"subscriber_count": 2_000}, now)
            young = ve.rising_metrics({"view_count": 8_000, "published_at": iso(now - 3600)},
                                      {"subscriber_count": 1_000}, now)
            if not (fresh["rise_score"] > old["rise_score"] and young["rise_score"] > old["rise_score"]):
                raise RuntimeError(f"old high-view videos still dominate: old={old['rise_score']} fresh={fresh['rise_score']} young={young['rise_score']}")
            if fresh["age_label"] != "2 days ago" or fresh["views_per_sub"] != 40.0 or "views/hr" not in fresh["views_per_hour_label"]:
                raise RuntimeError(f"rising labels are wrong: {fresh}")
            hidden = ve.rising_metrics({"view_count": 5000, "published_at": iso(now - 3600)}, {"subscriber_count": None}, now)
            if hidden["channel_subs_label"] != "subscribers hidden" or hidden["views_per_sub"] is not None:
                raise RuntimeError("hidden subscriber counts were not handled")
            # Channel lookup parses real channels.list shape and is used by the search.
            calls = []

            def fake_api(resource, params):
                calls.append((resource, dict(params)))
                if resource == "search":
                    return {"items": [{"id": {"videoId": "rrrrrrrrrrr"}}, {"id": {"videoId": "sssssssssss"}}]}
                if resource == "videos":
                    def v(vid, views, days_ago, ch):
                        return {"id": vid, "snippet": {"title": "Tiny Channel Breakout", "channelTitle": ch, "channelId": "UC" + ch * 8,
                                                       "liveBroadcastContent": "none", "publishedAt": iso(now - days_ago * 86400),
                                                       "thumbnails": {}},
                                "statistics": {"viewCount": str(views)}, "contentDetails": {"duration": "PT5M"},
                                "status": {"privacyStatus": "public", "embeddable": True, "license": "creativeCommon"}}
                    return {"items": [v("rrrrrrrrrrr", 5_000_000, 1000, "old"), v("sssssssssss", 400_000, 2, "new")]}
                if resource == "channels":
                    return {"items": [{"id": "UC" + "new" * 8, "snippet": {"title": "New Channel"},
                                       "statistics": {"subscriberCount": "900", "videoCount": "12", "viewCount": "90000"}}]}
                raise AssertionError("unexpected resource " + resource)

            saved_yd = (yd.auth_mode, yd._api_get)
            yd.auth_mode, yd._api_get = (lambda: "api_key"), fake_api
            yd.clear_cache()
            try:
                res = yd.search("tiny", 100_000, "any", "any", 10)
                if res["sort"] != "rising" or res["items"][0]["video_id"] != "sssssssssss":
                    raise RuntimeError(f"search did not rank the fresh small video first: {res.get('sort')} {[x['video_id'] for x in res['items']]}")
                top = res["items"][0]
                if top.get("rise_score") is None:
                    raise RuntimeError("search results are missing rising metrics")
                if top.get("hooks"):
                    raise RuntimeError(f"discover hooks should be hidden without transcript/frames: {top.get('hooks')}")
                if not any(c[0] == "channels" for c in calls) or ("UC" + "new" * 8) not in str(dict(calls)["channels"].get("id")):
                    raise RuntimeError(f"channel sizes were not requested in one batch: {calls}")
                if [c[0] for c in calls] != ["search", "videos", "channels"]:
                    raise RuntimeError(f"unexpected discovery API call order: {[c[0] for c in calls]}")
                by_views = yd.search("tiny", 100_000, "any", "any", 10, sort="views")
                if by_views["items"][0]["video_id"] != "rrrrrrrrrrr":
                    raise RuntimeError("sort=views did not rank by total views")
                try:
                    yd.search("tiny", 100_000, "any", "any", 10, sort="bogus")
                    raise RuntimeError("an invalid sort was accepted")
                except yd.DiscoverError:
                    pass
            finally:
                yd.auth_mode, yd._api_get = saved_yd
                yd.clear_cache()

            # ----- Rising/risk/hooks: rank, flag ratios/promos, hooks from transcript+frames only.
            now = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
            items = [
                {"id": "old_evergreen", "title": "Old evergreen", "view_count": 900000, "published_at": "2024-01-01T00:00:00Z", "channel_id": "c1"},
                {"id": "fresh_fast", "title": "Fresh fast", "view_count": 120000, "published_at": "2026-05-30T00:00:00Z", "channel_id": "c1"},
                {"id": "slow_new", "title": "Slow new", "view_count": 900, "published_at": "2026-05-31T00:00:00Z", "channel_id": "c1"},
            ]
            channels = {"c1": {"subscriber_count": 100000}}
            for it in items:
                ve.enrich_item(it, channels.get(it.get("channel_id")), now=now.timestamp())
            ranked = sorted(items, key=lambda x: x.get("rise_score") or 0, reverse=True)
            top = ranked[0]
            if top["id"] != "fresh_fast":
                raise RuntimeError(f"expected fresh_fast to rank first, got {top['id']}")
            if top.get("rise_score") is None:
                raise RuntimeError("search results are missing rising metrics")
            if top.get("hooks"):
                raise RuntimeError(f"discover hooks should be hidden without transcript/frames: {top.get('hooks')}")
            if ranked[-1]["id"] != "old_evergreen":
                raise RuntimeError("freshness weighting failed: old evergreen should rank last")
            risk = ve.classify_risk("Funny cartoon compilation")
            if risk.get("label") != "High risk":
                raise RuntimeError(f"cartoon should be High risk: {risk}")
            if ve.classify_risk("My original park video").get("label") != "No warning found (not verified)":
                raise RuntimeError("plain title should be No warning found (not verified)")
            promo_risk = ve.classify_risk("Acme Product Promo")
            if promo_risk.get("label") != "Check carefully":
                raise RuntimeError(f"promo should be Check carefully: {promo_risk}")
            big = {"title": "viral", "view_count": 5000000, "published_at": "2026-05-30T00:00:00Z"}
            ve.enrich_item(big, {"subscriber_count": 100}, now=now.timestamp())
            if not big.get("views_per_sub_label") or "channel subs" not in big["views_per_sub_label"]:
                raise RuntimeError(f"relative audience metric missing: {big.get('views_per_sub_label')}")
            if big.get("risk") != "Check carefully" or not big.get("ratio_suspicious"):
                raise RuntimeError(f"very high view/sub ratio should be flagged: {big.get('risk')} {big.get('ratio_warning')}")
            normal = {"title": "normal", "view_count": 5000000, "published_at": "2026-05-30T00:00:00Z"}
            ve.enrich_item(normal, {"subscriber_count": 500000}, now=now.timestamp())
            if big.get("rise_score", 999) > normal.get("rise_score", 0) + 0.05:
                raise RuntimeError(f"suspicious ratio inflated rising score: {big.get('rise_score')} > {normal.get('rise_score')}")
            # Hooks: never from raw title; only from transcript/frames.
            no_evidence = ve.generate_hooks("Why This Camera Failed", "Retro Lab")
            if no_evidence:
                raise RuntimeError(f"hooks must not be generated from raw title alone: {no_evidence}")
            hooks = ve.generate_hooks(transcript="the camera shutter jammed before the shot", frame_note="close-up of a broken camera")
            if [h["style"] for h in hooks] != ["question", "claim", "watch"] or any(h["seconds"] != 2 for h in hooks):
                raise RuntimeError(f"hooks have the wrong shape: {hooks}")
            joined = " ".join(h["text"].lower() for h in hooks)
            if "why this camera failed" in joined:
                raise RuntimeError(f"hook must not insert raw title: {hooks}")
            if "camera shutter jammed" not in joined and "broken camera" not in joined:
                raise RuntimeError(f"hooks not grounded in transcript/frames: {hooks}")
            script = ve.suggested_script({"title": "Why This Camera Failed", "channel": "Retro Lab", "hooks": hooks})
            if len(script["sections"]) != 5 or "rewrite" not in script["note"].lower() or hooks[2]["text"] not in script["full_text"]:
                raise RuntimeError(f"suggested commentary script is incomplete: {script}")

            # ----- Series builder: numbering advances and the format is validated.
            saved = ve.save_series({"name": "Why this went wrong", "niche": "retro tech",
                                    "format": "Why {topic} went wrong, part {part}", "next_part": 4})
            sid = saved["series"]["id"]
            attr = {"creator": "Retro Lab", "title": "Why This Camera Failed",
                    "source_url": "https://www.youtube.com/watch?v=rrrrrrrrrrr", "license": "creativeCommon"}
            ep4 = ve.build_episode(sid, {"topic": "the hoverboard recall", "video_id": "rrrrrrrrrrr", "attribution": attr})
            if ep4["episode"]["part"] != 4 or ep4["episode"]["title"] != "Why the hoverboard recall went wrong, part 4":
                raise RuntimeError(f"series episode numbering/title is wrong: {ep4['episode']}")
            if ep4["series"]["next_part"] != 5:
                raise RuntimeError("series next part did not advance")
            for needle in ("Retro Lab", "Creative Commons Attribution", "Disclaimer", "Part 4 of Why this went wrong"):
                if needle not in ep4["episode"]["description"]:
                    raise RuntimeError(f"series description is missing {needle!r}: {ep4['episode']['description']}")
            ep5 = ve.build_episode(sid, {"topic": "the hoverboard recall", "attribution": attr})
            if ep5["episode"]["part"] != 5:
                raise RuntimeError("second episode was not numbered part 5")
            for bad in ({"name": "X", "format": "No part placeholder {topic}"},
                        {"name": "X", "format": "Bad {unknown} {part}"}, {"name": "", "format": "{part}"}):
                try:
                    ve.save_series(bad)
                    raise RuntimeError(f"invalid series was accepted: {bad}")
                except ValueError:
                    pass
            if ve.list_series()["series"][0]["next_part"] != 6:
                raise RuntimeError("series list did not persist")
            client = app_module.app.test_client()
            r = client.get("/api/series")
            if r.status_code != 200 or not r.get_json().get("ok") or len(r.get_json()["series"]) != 1:
                raise RuntimeError(f"/api/series returned the wrong result: {r.status_code} {r.get_json()}")
            bad = client.post("/api/series", json={"name": "X", "format": "no part"})
            if bad.status_code != 400 or bad.get_json().get("ok"):
                raise RuntimeError("invalid series format was not rejected by the API")
            ve.delete_series(sid)
            if ve.list_series()["series"]:
                raise RuntimeError("series was not deleted")

            # ----- Originality meter: "just cropped and captioned" scores 0 and is blocked.
            meta_cc = {"license": "creativeCommon", "source_video_id": "rrrrrrrrrrr"}
            base = {"title": "Auto title", "default_title": "Auto title", "description": "auto desc",
                    "auto_description": "auto desc", "camera": {"mode": "track"}, "extras": {}}
            repost = ve.score_originality(uid, base, meta_cc)
            if repost["score"] != 0 or repost["pass"] or not repost["required"]:
                raise RuntimeError(f"a plain crop+cap was not blocked: {repost}")
            own = ve.score_originality(uid, {**base, "camera": {"mode": "manual", "keyframes": [{}, {}]}}, meta_cc)
            if own["score"] != 25 or own["pass"]:
                raise RuntimeError(f"manual keyframes alone should give 25 edits points: {own['score']}")
            # A saved commentary recording counts for voice without any client checkbox.
            cdir = config.VIEWS_DIR / "commentary" / "rrrrrrrrrrr"
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "voice_1700000000000.webm").write_bytes(b"fake recording")
            (cdir / "meta.json").write_text('{"active": "voice_1700000000000.webm", "recordings": [{"filename": "voice_1700000000000.webm", "kind": "voice", "duration": 12}]}', encoding="utf-8")
            first = ve.score_originality(uid, base, meta_cc)
            if first["score"] != 25 or first["pass"] or not first["voice_recording"] or first["voice_recording"]["kind"] != "voice":
                raise RuntimeError(f"commentary recording was not counted for voice: {first}")
            mixed = ve.score_originality(uid, {**base, "extras": {"own_edits": True, "own_text": True}}, meta_cc)
            if mixed["score"] != 60 or not mixed["pass"]:
                raise RuntimeError(f"voice + edits + text should pass with 60: {mixed['score']}")
            cmp_only = ve.score_originality(uid, {**base, "extras": {"own_edits": True, "comparison": True, "comparison_note": "short"}}, meta_cc)
            if cmp_only["score"] != 50 or cmp_only["pillars"][3]["points"] != 0:
                raise RuntimeError(f"a too-short comparison note earned points: {cmp_only['pillars'][3]}")
            cmp_ok = ve.score_originality(uid, {**base, "extras": {"comparison": True, "comparison_note": "Compared with the 2024 model that fixed the battery."}}, meta_cc)
            if cmp_ok["score"] != 50 or not cmp_ok["pass"]:
                raise RuntimeError(f"voice + valid comparison should pass at 50: {cmp_ok['score']}")
            # AI/generated voiceovers stored by Auto Create are not the user's own voice.
            ai_voice = ve.score_originality(uid, base, meta_cc, commentary_info={"key": "rrrrrrrrrrr", "filename": "voice_1.m4a", "kind": "voice", "generated": True})
            if ai_voice["score"] != 0 or ai_voice["pillars"][0]["points"] != 0:
                raise RuntimeError(f"AI voiceover was counted as the user's own voice: {ai_voice}")
            own_upload = ve.score_originality(uid, base, {})
            if own_upload["required"] or own_upload["score"] != 0:
                raise RuntimeError("a non-CC upload should score 0 but not be required to pass")
            # Validation happens server-side in the publish endpoint.
            def write_recording(key, kind="voice", name="voice_1700000000001.webm"):
                d = config.VIEWS_DIR / "commentary" / key
                d.mkdir(parents=True, exist_ok=True)
                (d / name).write_bytes(b"fake recording")
                (d / "meta.json").write_text('{"active": "%s", "recordings": [{"filename": "%s", "kind": "%s", "duration": 12}]}' % (name, name, kind), encoding="utf-8")

            out_dir = config.OUTPUT_DIR / uid
            out_dir.mkdir(parents=True, exist_ok=True)
            clip_name = "clip1_0-5_abcdef.mp4"
            (out_dir / clip_name).write_bytes(b"fake mp4")
            (config.UPLOAD_DIR / f"{uid}.json").write_text('{"license": "creativeCommon", "source_video_id": "rrrrrrrrrrr"}', encoding="utf-8")
            youtube_auth.status = lambda existing=None: {"connected": True, "upload_allowed": True, "scopes": []}
            created = []

            def fake_create(upload_id, options, **kw):
                created.append((upload_id, options, kw))
                return {"id": "b" * 32}
            app_module.jobs.create_job = fake_create
            app_module.jobs.start = lambda *a, **k: None
            publish = {"upload_id": uid, "filename": clip_name, "title": "Auto title", "description": "Retro Lab credit. Disclaimer.",
                       "creator": "Retro Lab", "privacy": "private"}
            r = client.post("/api/youtube/upload", json=publish)
            if r.status_code != 400 or "originality" not in str(r.get_json().get("error", "")).lower() or created:
                raise RuntimeError(f"a CC clip below 50 was not blocked by the publish endpoint: {r.status_code} {r.get_json()}")
            r = client.post("/api/youtube/upload", json={**publish, "extras": {"own_edits": True, "own_text": True}})
            if r.status_code != 200 or not r.get_json().get("ok") or len(created) != 1:
                raise RuntimeError(f"a CC clip at 60 was not allowed: {r.status_code} {r.get_json()}")
            # A recording keyed by the source video is found via the upload metadata.
            write_recording("rrrrrrrrrrr")
            r = client.post("/api/originality/score", json={**publish, "upload_id": uid, "default_title": "Auto title", "auto_description": "auto desc"})
            d = r.get_json()
            # voice (25) + a description rewritten away from the automatic one (10) = 35
            if r.status_code != 200 or not d.get("ok") or d["score"] != 35 or not d["voice_recording"] or d["pillars"][0]["points"] != 25:
                raise RuntimeError(f"/api/originality/score did not find the source-keyed recording: {r.status_code} {d}")
            # Commentary validation and serving.
            r = client.get("/media/commentary/rrrrrrrrrrr/voice_1700000000001.webm")
            if r.status_code != 200 or r.data != b"fake recording":
                raise RuntimeError("saved commentary recording is not served")
            (cdir / "voice_1700000000002.m4a").write_bytes(b"fake m4a")
            r = client.get("/media/commentary/rrrrrrrrrrr/voice_1700000000002.m4a")
            if r.status_code != 200 or r.mimetype != "audio/mp4":
                raise RuntimeError(f".m4a recording served with the wrong type: {r.status_code} {r.mimetype}")
            if client.get("/media/commentary/rrrrrrrrrrr/..%2Fmeta.json").status_code != 404:
                raise RuntimeError("commentary media route allowed path traversal")
            r = client.get("/api/commentary/rrrrrrrrrrr")
            if r.status_code != 200 or r.get_json()["active"] != "voice_1700000000001.webm":
                raise RuntimeError(f"/api/commentary state is wrong: {r.get_json()}")
            r = client.post("/api/commentary/rrrrrrrrrrr/active", json={"filename": ""})
            if r.status_code != 200 or r.get_json()["active"] != "":
                raise RuntimeError("could not clear the active recording")
            r = client.post("/api/commentary/rrrrrrrrrrr/active", json={"filename": "../../meta.json"})
            if r.status_code != 400:
                raise RuntimeError("an invalid active recording name was accepted")
            try:
                commentary.save_recording("bad key!", "voice", type("F", (), {"filename": "x.webm", "mimetype": "audio/webm", "save": lambda self, p: None})())
                raise RuntimeError("an invalid commentary key was accepted")
            except commentary.CommentaryError:
                pass
            # A non-JSON write to a state-changing endpoint is still rejected (CSRF guard).
            r = client.post("/api/commentary/rrrrrrrrrrr/active", data="filename=x", content_type="application/x-www-form-urlencoded")
            if r.status_code != 415:
                raise RuntimeError(f"commentary active endpoint accepted a non-JSON write: {r.status_code}")

            # ----- Monetisation tracker: goals, days left, formats (with an honest fallback without analytics).
            ve._today = lambda: dt.date(2026, 1, 1)
            info = ve._goal_date_info("2026-01-11")
            if info["days_left"] != 10 or "10 days left" not in info["days_note"]:
                raise RuntimeError(f"days-left math is wrong: {info}")
            if ve._goal_date_info("2025-12-01")["days_left"] != 0 or "passed" not in ve._goal_date_info("2025-12-01")["days_note"]:
                raise RuntimeError("a past goal date should show 0 days left and say it passed")
            if ve._goal_date_info("not-a-date")["days_left"] is not None:
                raise RuntimeError("an invalid goal date produced days left")
            if ve._video_format(45) != "Shorts" or ve._video_format(61) != "Long-form" or ve._parse_duration("PT1M2S") != 62:
                raise RuntimeError("format/duration helpers are wrong")

            def api_get(resource, params):
                if resource == "channels":
                    return {"items": [{"id": "UCmine", "snippet": {"title": "My Channel"},
                                       "statistics": {"subscriberCount": "250", "viewCount": "90000", "videoCount": "3"},
                                       "contentDetails": {"relatedPlaylists": {"uploads": "UUuploads123"}}}]}
                if resource == "playlistItems":
                    return {"items": [{"contentDetails": {"videoId": v}} for v in ("shortvid001", "longvid0001", "oldvid00001")]}
                if resource == "videos":
                    return {"items": [
                        {"id": "shortvid001", "snippet": {"title": "Short", "publishedAt": "2025-12-20T00:00:00Z"},
                         "statistics": {"viewCount": "30000"}, "contentDetails": {"duration": "PT45S"}},
                        {"id": "longvid0001", "snippet": {"title": "Long", "publishedAt": "2025-12-10T00:00:00Z"},
                         "statistics": {"viewCount": "12000"}, "contentDetails": {"duration": "PT15M"}},
                        {"id": "oldvid00001", "snippet": {"title": "Old short", "publishedAt": "2024-01-01T00:00:00Z"},
                         "statistics": {"viewCount": "999999"}, "contentDetails": {"duration": "PT30S"}},
                    ]}
                raise AssertionError("unexpected resource " + resource)

            youtube_auth.api_get = api_get
            youtube_auth.analytics_get = lambda params: (_ for _ in ()).throw(youtube_auth.YouTubeError("no analytics scope"))
            youtube_auth.status = lambda existing=None: {"connected": True, "upload_allowed": True, "scopes": ["https://www.googleapis.com/auth/youtube.readonly"]}
            ve.clear_monetisation_cache()
            ve._MON_CACHE.clear()
            mon = ve.monetisation(force=True)
            subs_goal = next(g for g in mon["goals"] if g["key"] == "subscribers")
            shorts_goal = next(g for g in mon["goals"] if g["key"] == "shorts_views")
            watch_goal = next(g for g in mon["goals"] if g["key"] == "watch_hours")
            if subs_goal["current"] != 250 or subs_goal["needed"] != 750 or subs_goal["met"]:
                raise RuntimeError(f"subscriber goal is wrong: {subs_goal}")
            if shorts_goal["estimate"] is not True or shorts_goal["current"] != 30000 or shorts_goal["needed"] != 9_970_000:
                raise RuntimeError(f"Shorts estimate is wrong without analytics: {shorts_goal}")
            if watch_goal["available"] or mon["analytics"] or mon["formats_metric"] != "views" or mon["eligible"] is not False:
                raise RuntimeError(f"no-analytics fallback is not honest: {mon}")
            fmts = {f["format"]: f for f in mon["formats"]}
            if fmts["Shorts"]["views"] != 30000 or fmts["Long-form"]["views"] != 12000 or mon["formats"][0]["format"] != "Shorts":
                raise RuntimeError(f"format fallback is wrong (old uploads must be excluded): {mon['formats']}")
            if "analytics" not in mon["formats_note"].lower():
                raise RuntimeError("fallback formats are not labelled")
            # Nearer subscriber milestones (next: 100, then the 500-subscriber early tier).
            m100 = next(g for g in mon["goals"] if g["key"] == "subs_100")
            m500 = next(g for g in mon["goals"] if g["key"] == "subs_500")
            if not m100["met"] or m100["target"] != 100:
                raise RuntimeError(f"nearer milestone 100 is wrong: {m100}")
            if m500["met"] or m500["needed"] != 250 or m500["target"] != 500:
                raise RuntimeError(f"nearer milestone 500 is wrong: {m500}")
            if mon["next_milestone"] is None or mon["next_milestone"]["target"] != 500 or mon["next_milestone"]["needed"] != 250:
                raise RuntimeError(f"next milestone is wrong: {mon['next_milestone']}")
            bar = mon["bar"]
            if bar["key"] != "standard" or bar["watch_hours"] != 4000 or bar["shorts_views"] != 10_000_000 or not bar["upcoming"]:
                raise RuntimeError(f"bar info is wrong: {bar}")
            if "750 more subscribers, plus either the Shorts views or the watch hours." not in mon["eligibility_note"]:
                raise RuntimeError(f"eligibility note wording is wrong: {mon['eligibility_note']}")
            # The new-applicant ad-revenue bar (20M Shorts OR 8,000 watch hours) switches on 2027-02-01.
            old_today = ve._today
            ve._today = lambda: dt.date(2027, 3, 1)
            mon_new = ve.monetisation(force=True)
            g_new_shorts = next(g for g in mon_new["goals"] if g["key"] == "shorts_views")
            g_new_watch = next(g for g in mon_new["goals"] if g["key"] == "watch_hours")
            if g_new_shorts["target"] != 20_000_000 or g_new_watch["target"] != 8000:
                raise RuntimeError(f"new-applicant bar targets did not switch: {g_new_shorts['target']} {g_new_watch['target']}")
            if mon_new["bar"]["key"] != "new_applicant" or mon_new["bar"]["upcoming"]:
                raise RuntimeError(f"bar info should reflect the new bar: {mon_new['bar']}")
            ve._today = old_today
            # Now with analytics: subscribers per format, exact watch hours, eligibility.
            ve._MON_CACHE.clear()

            def analytics_get(params):
                if "subscribersGained" in params.get("metrics", "") and params.get("dimensions") == "video":
                    if params.get("startDate") == "2026-01-01":
                        return {"columnHeaders": [{"name": "video"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "subscribersGained"}], "rows": []}
                    if (dt.date.fromisoformat(params["endDate"]) - dt.date.fromisoformat(params["startDate"])).days == 90:
                        return {"columnHeaders": [{"name": "video"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "subscribersGained"}],
                                "rows": [["shortvid001", 20000, 100, 40], ["oldvid00001", 5000, 20, 0]]}
                    return {"columnHeaders": [{"name": "video"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}, {"name": "subscribersGained"}],
                            "rows": [["shortvid001", 25000, 300, 40], ["longvid0001", 8000, 12000, 60]]}
                raise AssertionError("unexpected analytics request " + str(params))

            youtube_auth.analytics_get = analytics_get
            youtube_auth.status = lambda existing=None: {"connected": True, "upload_allowed": True,
                "scopes": ["https://www.googleapis.com/auth/youtube.readonly", "https://www.googleapis.com/auth/yt-analytics.readonly"]}
            ve._MON_CACHE.clear()
            mon = ve.monetisation(force=True)
            watch_goal = next(g for g in mon["goals"] if g["key"] == "watch_hours")
            shorts_goal = next(g for g in mon["goals"] if g["key"] == "shorts_views")
            if not mon["analytics"] or abs(watch_goal["current"] - 205.0) > 0.01 or watch_goal["met"]:
                raise RuntimeError(f"watch hours from analytics are wrong: {watch_goal}")
            if shorts_goal["estimate"] is not False or shorts_goal["current"] != 25000:
                raise RuntimeError(f"Shorts views from the 90-day analytics report are wrong: {shorts_goal}")
            if mon["formats_metric"] != "subscribers" or mon["formats"][0]["format"] != "Long-form" or mon["formats"][0]["subscribers_gained"] != 60:
                raise RuntimeError(f"subscribers by format is wrong: {mon['formats']}")
            if mon["eligible"] is not False or "subscribers" not in mon["missing"]:
                raise RuntimeError(f"eligibility should still be false at 250 subscribers: {mon['eligible']} {mon['missing']}")
            # Goal date round-trip through the API.
            r = client.post("/api/monetisation/goal", json={"goal_date": "2026-01-11"})
            if r.status_code != 200 or not r.get_json().get("ok") or r.get_json().get("days_left") != 10:
                raise RuntimeError(f"goal date endpoint is wrong: {r.status_code} {r.get_json()}")
            r = client.post("/api/monetisation/goal", json={"goal_date": "tomorrow"})
            if r.status_code != 400:
                raise RuntimeError("an invalid goal date was accepted by the API")
            # A YouTube API failure must degrade the tracker (never HTTP 500) and the
            # goal date must still report success.
            youtube_auth.api_get = lambda resource, params: (_ for _ in ()).throw(
                youtube_auth.YouTubeError("simulated API failure"))
            ve.clear_monetisation_cache()
            ve._MON_CACHE.clear()
            r = client.get("/api/monetisation")
            d = r.get_json()
            if r.status_code != 200 or not d.get("ok") or d.get("ready") is not False or "simulated" not in d.get("message", ""):
                raise RuntimeError(f"monetisation error was not degraded cleanly: {r.status_code} {d}")
            r = client.post("/api/monetisation/goal", json={"goal_date": "2026-02-01"})
            d = r.get_json()
            if r.status_code != 200 or not d.get("ok") or d.get("goal_date") != "2026-02-01" or d.get("monetisation", {}).get("ready") is not False:
                raise RuntimeError(f"goal save with a broken tracker failed: {r.status_code} {d}")
            # Non-object JSON bodies must be rejected cleanly, not crash with a 500.
            r = client.post("/api/series", json=[1, 2])
            if r.status_code == 500:
                raise RuntimeError("a JSON array crashed /api/series")
            return "rising rank, hooks, script, series numbering, originality gate, commentary storage, tracker math OK"
        finally:
            config.VIEWS_DIR, config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR = saved_dirs
            ve._today, youtube_auth.status, youtube_auth.api_get, youtube_auth.analytics_get = saved_mon
            app_module.jobs.create_job, app_module.jobs.start = saved_jobs
            ve._MON_CACHE.clear()
            commentary.cleanup_old(0)
    check("Views Engine: rising rank, hooks, series, originality, commentary, monetisation", views_tools)

    def auto_create_tools():
        import hashlib
        import json
        import uuid
        import config
        import app as app_module
        from services import auto_create as ac, commentary

        saved_dirs = (config.VIEWS_DIR, config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR)
        root = tmp / "auto"
        config.VIEWS_DIR, config.UPLOAD_DIR = root / "views", root / "uploads"
        config.OUTPUT_DIR, config.WORK_DIR = root / "outputs", root / "work"
        for folder in (config.VIEWS_DIR, config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR):
            folder.mkdir(parents=True, exist_ok=True)
        uid, key = uuid.uuid4().hex, "rrrrrrrrrrr"
        up = config.UPLOAD_DIR / f"{uid}.mp4"
        shutil.copyfile(video, up)
        (config.UPLOAD_DIR / f"{uid}.json").write_text(json.dumps({
            "original_name": "selftest.mp4", "title": "Why This Camera Failed", "creator": "Retro Lab",
            "source_url": f"https://www.youtube.com/watch?v={key}", "license": "creativeCommon",
            "source_video_id": key}), encoding="utf-8")
        sid = None
        saved = (ac.transcribe, ac.list_tts_voices, ac._synthesize_tts)
        from services import youtube_auth as ya
        saved_auth = (ya.status, app_module.jobs.create_job, app_module.jobs.start)
        spoken = []          # guards: the self-test must never reach a real YouTube upload

        def forbid_upload(*args, **kwargs):
            spoken.append(1)
            raise RuntimeError("self-test tried to start a real upload")

        ya.status = lambda: {"configured": False, "connected": False, "upload_allowed": False, "channel": None}
        app_module.jobs.create_job = forbid_upload
        app_module.jobs.start = forbid_upload
        voice_wav = tmp / "audio.wav"
        # A short silent WAV the fake TTS "returns" so the render step can read it.
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "45",
                        str(voice_wav)], check=True, creationflags=getattr(vp, "_NO_WINDOW", 0))

        lines = ["Most people think a good short video needs a big budget and a complicated setup.",
                 "But the truth is simpler than that.",
                 "The strongest clips usually start with one clear idea and one honest moment.",
                 "Look closely at how the camera stays still while the speaker talks.",
                 "Nothing is rushing you, and the frame gives the words room to land.",
                 "When you make your own version, keep the pace steady and cut the extra setup.",
                 "Let the audience discover the point with you instead of telling them everything."]

        def fake_transcribe(wav_path, duration, on_progress=None, model_name=None, language=None):
            if on_progress:
                on_progress(0.5)
            segs = [{"start": 1.0 + i * 4.0, "end": 4.6 + i * 4.0, "text": s} for i, s in enumerate(lines)]
            return {"language": "en", "segments": segs, "model": "selftest-mock"}

        def fake_tts(text, voice_name, session_id, on_progress=None):
            if on_progress:
                on_progress(0.5)
            duration = float(ac._ffprobe(voice_wav)["duration"])
            words = ac._timed_words(text, 0.1, max(1.0, duration - 0.4))
            return {"path": voice_wav, "duration": duration, "words": words}

        # Cloud TTS provider (mocked HTTP endpoint; no real API key / network).
        import io, wave, urllib.request as _urlreq
        class _FakeResp:
            def __init__(self, data): self._d = data
            def read(self): return self._d
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def _tiny_wav_bytes(seconds=0.4, rate=16000):
            buf = io.BytesIO(); n = int(rate * seconds)
            with wave.open(buf, 'wb') as wf:
                wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)
                wf.writeframes(b'\x00\x00' * n)
            return buf.getvalue()
        def fake_urlopen(req, timeout=120):
            body = json.loads(req.data.decode('utf-8'))
            assert body.get('input')
            assert req.get_header('Authorization') == 'Bearer test-key'
            assert '/audio/speech' in req.full_url
            return _FakeResp(_tiny_wav_bytes(0.35))
        saved_urlopen = _urlreq.urlopen
        saved_env = {k: os.environ.get(k) for k in ("CLIPFORGE_TTS_PROVIDER","CLIPFORGE_TTS_BASE_URL","CLIPFORGE_TTS_API_KEY","CLIPFORGE_TTS_MODEL","CLIPFORGE_TTS_VOICE")}
        cloud_sid = uuid.uuid4().hex
        (ac._session_dir(cloud_sid)).mkdir(parents=True, exist_ok=True)
        try:
            os.environ["CLIPFORGE_TTS_PROVIDER"] = "openai"
            os.environ["CLIPFORGE_TTS_BASE_URL"] = "https://example.test/v1"
            os.environ["CLIPFORGE_TTS_API_KEY"] = "test-key"
            os.environ["CLIPFORGE_TTS_MODEL"] = "gpt-4o-mini-tts"
            os.environ["CLIPFORGE_TTS_VOICE"] = "alloy"
            _urlreq.urlopen = fake_urlopen
            ac._VOICES_CACHE.update({"at": 0, "voices": []})
            voices = ac.list_tts_voices(force=True)
            if not any(v.get("provider") == "cloud" and v.get("name") == "alloy" for v in voices):
                raise RuntimeError(f"cloud TTS voice not listed: {voices[:3]}")
            cloud = ac._synthesize_tts_cloud("Hello there. This is a test.", "alloy", cloud_sid, on_progress=lambda f: None)
            if cloud["duration"] <= 0 or not cloud["words"] or not Path(cloud["path"]).is_file():
                raise RuntimeError(f"cloud TTS did not produce audio: {cloud}")
        finally:
            _urlreq.urlopen = saved_urlopen
            for k, v in saved_env.items():
                if v is None: os.environ.pop(k, None)
                else: os.environ[k] = v
            ac._VOICES_CACHE.update({"at": 0, "voices": []})
            shutil.rmtree(ac._session_dir(cloud_sid), ignore_errors=True)

        def wait_for(s, want=None, timeout=240):
            t0 = time.time()
            while time.time() - t0 < timeout:
                cur = ac.get_session(s)
                statuses = {x["key"]: x["status"] for x in cur["steps"]}
                if cur["running"]:
                    time.sleep(0.4)
                    continue
                if any(v == "failed" for v in statuses.values()):
                    return cur
                if want and statuses.get(want[0]) == want[1]:
                    return cur
                if not want and all(v == "done" for v in statuses.values()):
                    return cur
                time.sleep(0.4)
            return ac.get_session(s)

        try:
            ac.transcribe = fake_transcribe
            ac.list_tts_voices = lambda force=False: [{"name": "Test Voice", "gender": "Neutral", "culture": "en-US"}]
            ac._synthesize_tts = fake_tts
            # Structure varies with the video/title seed instead of being fixed.
            names = {ac.STRUCTURES[hashlib.sha1(f"{k}|title|Some transcript".encode()).digest()[0] % len(ac.STRUCTURES)]["name"]
                     for k in range(16)}
            if len(names) < 2:
                raise RuntimeError("script structure does not vary between videos")
            client = app_module.app.test_client()
            r = client.get("/api/auto/voices")
            if r.status_code != 200 or not r.get_json().get("ok"):
                raise RuntimeError("/api/auto/voices failed")
            if client.post("/api/auto/create", data="key=x", content_type="text/plain").status_code != 415:
                raise RuntimeError("Auto Create accepted a non-JSON state-changing write")
            try:
                ac.create_session({"key": key, "upload_id": uid, "title": "Funny Cartoon Adventures",
                                   "channel": "Test", "url": f"https://www.youtube.com/watch?v={key}",
                                   "license": "creativeCommon"})
                raise RuntimeError("Auto Create was not blocked for a high-risk source")
            except ac.AutoCreateError as exc:
                if "High risk" not in str(exc) and "cartoon" not in str(exc):
                    raise RuntimeError(f"block message does not say why: {exc}")
            s = ac.create_session({"key": key, "upload_id": uid, "title": "Why This Camera Failed",
                                   "channel": "Retro Lab", "url": f"https://www.youtube.com/watch?v={key}",
                                   "license": "creativeCommon"})
            sid = s["id"]
            s = wait_for(sid, ("voice", "waiting"))
            if any(x["status"] == "failed" for x in s["steps"]):
                raise RuntimeError(f"analyse/script failed: {[(x['key'], x['error']) for x in s['steps'] if x['status'] == 'failed']}")
            if len(s["hooks"]) != 3 or not s["script"] or not (20 <= s["script"]["est_seconds"] <= 40):
                raise RuntimeError(f"hooks/script shape is wrong: {s['hooks']} {s['script']}")
            if not s["analysis"] or not s["analysis"]["frames"]:
                raise RuntimeError("analysis has no sampled key frames")
            # Grounding: local script may only quote the transcript and report frame observations.
            body = s["script"]["text"].lower()
            transcript_lines = [x.lower() for x in lines]
            quoted = any(" ".join(line.split()[:6]) in body for line in transcript_lines if len(line.split()) >= 6)
            if not quoted or "frames" not in body:
                raise RuntimeError(f"local script is not grounded in transcript + frames: {s['script']['text']}")
            if any(t.lower() in body for t in ("http://", "https://")) or "made up" in body:
                raise RuntimeError("local script added facts that are not in the transcript or frames")
            if s["can_approve"]:
                raise RuntimeError("approval was possible before a voice/preview existed")
            # Template draft + TTS alone must NOT pass originality (req 3).
            if s["script"].get("source") != "local" or s["script"].get("label") != "template draft":
                raise RuntimeError(f"script should be labelled template draft when AI is not configured: {s['script']}")
            if "No AI provider is configured" not in (s["script"].get("note") or ""):
                raise RuntimeError(f"template draft should say no AI provider configured: {s['script'].get('note')}")
            s = ac.request_voice(sid, {"mode": "tts", "voice": "Test Voice"})
            s = wait_for(sid)
            bad = [(x["key"], x["error"]) for x in s["steps"] if x["status"] != "done"]
            if bad:
                raise RuntimeError(f"Auto Create pipeline did not finish: {bad}")
            if not s["preview"] or not s["preview"]["captions"] or not s["voice"] or not s["metadata"]:
                raise RuntimeError("preview, captions, voice or metadata missing")
            desc = s["metadata"]["description"]
            for needle in ("Retro Lab", "Creative Commons Attribution", f"https://www.youtube.com/watch?v={key}", "Disclaimer"):
                if needle not in desc:
                    raise RuntimeError(f"metadata description is missing {needle!r}")
            if not s["can_approve"]:
                raise RuntimeError("a finished preview + metadata should be approvable")
            if ac._originality(ac._load(sid))["score"] != 0:
                raise RuntimeError("generated template + TTS earned originality points without user work")
            if s.get("contribution_ok"):
                raise RuntimeError("template draft + TTS alone should not count as a user contribution")
            # Publishing is blocked until Approve, and template+TTS alone is blocked.
            try:
                ac.prepare_publish(sid)
                raise RuntimeError("prepare_publish allowed an unapproved clip")
            except ac.AutoCreateError:
                pass
            try:
                ac.approve(sid)
                raise RuntimeError("approve allowed template text plus TTS alone")
            except ac.AutoCreateError as exc:
                if "own contribution" not in str(exc).lower() and "template" not in str(exc).lower():
                    raise RuntimeError(f"approve block message is unclear: {exc}")
            # Re-submitting unchanged text or an opinion already in the template is not a contribution.
            before = ac.get_session(sid)
            same = ac.update_script(sid, {"script": before["script"]["text"],
                                          "opinion": before["script"]["text"].split()[1]})
            if same["contribution_ok"] or same["revision"] != before["revision"]:
                raise RuntimeError("unchanged script / already-present opinion counted as a contribution")
            # Add own opinion (user contribution) -> must regenerate voice/preview.
            s2 = ac.update_script(sid, {"script": s["script"]["text"], "opinion": "I think the still frame is the strongest part."})
            if s2["approved"] or "still frame is the strongest part" not in s2["script"]["text"]:
                raise RuntimeError("editing the script did not reset approval / append the opinion")
            if not s2.get("contribution_ok"):
                raise RuntimeError("adding an opinion should count as a user contribution")
            try:
                ac.approve(sid)
                raise RuntimeError("approve succeeded after the script changed (preview stale)")
            except ac.AutoCreateError:
                pass
            s2 = ac.request_voice(sid, {"mode": "tts", "voice": "Test Voice"})
            s2 = wait_for(sid)
            if any(x["status"] != "done" for x in s2["steps"]):
                raise RuntimeError(f"pipeline did not finish after opinion edit: {[(x['key'], x['status'], x['error']) for x in s2['steps']]}")
            a = ac.approve(sid)
            if not a["approved"] or not a["originality"]["pass"]:
                raise RuntimeError(f"approval failed after user contribution: {a['originality']}")
            info = ac.prepare_publish(sid)
            if info["privacy_default"] != "private":
                raise RuntimeError("publishing did not default to private")
            # Edit again to reset approval (for later checks).
            s2b = ac.update_script(sid, {"script": s2["script"]["text"] + " One more honest thought.", "opinion": ""})
            if s2b["approved"] or s2b.get("can_approve"):
                raise RuntimeError("editing the script did not reset approval")
            # Only a failed step can be retried, and retrying resumes from that step.
            try:
                ac.retry_step(sid, "render")
                raise RuntimeError("a non-failed step was retried")
            except ac.AutoCreateError:
                pass

            def fail_voice(sess):
                sess["steps"]["voice"].update({"status": "failed", "error": "simulated failure"})
            ac._mutate(sid, fail_voice)
            analyse_before = ac.get_session(sid)["steps"][0]["detail"]
            ac.retry_step(sid, "voice")
            s3 = wait_for(sid)
            if any(x["status"] != "done" for x in s3["steps"]):
                raise RuntimeError(f"retry from the failed voice step did not finish: {[(x['key'], x['status'], x['error']) for x in s3['steps']]}")
            if s3["steps"][0]["detail"] != analyse_before:
                raise RuntimeError("retry re-ran the analyse step instead of resuming from voice")
            # Metadata validation rejects missing credit/disclaimer.
            try:
                ac.update_metadata(sid, {"title": "New title", "description": "no credit here"})
                raise RuntimeError("metadata without credit/disclaimer was accepted")
            except ac.AutoCreateError:
                pass
            s4 = ac.update_metadata(sid, {"title": "A new grounded title #shorts", "description": desc + "\nMy own edit."})
            if s4["approved"]:
                raise RuntimeError("editing metadata did not reset approval")
            # Route-level guards: publishing requires YouTube + approval; the upload itself is stubbed, never started.
            if client.post(f"/api/auto/{sid}/publish", json={"privacy": "private"}).status_code not in (401, 403):
                raise RuntimeError("Auto Create publish did not require a connected YouTube account")
            ya.status = lambda: {"configured": True, "connected": True, "upload_allowed": True, "channel": {"title": "Stub"}}
            created = []

            class _NoStart:
                id = "stubjob"

            def fake_job(upload_id, options, stages=None, kind="job", client_token=None):
                created.append({"upload_id": upload_id, "options": options, "kind": kind})
                return dict(_NoStart.__dict__)
            app_module.jobs.create_job = fake_job
            app_module.jobs.start = lambda *a, **k: None
            blocked = client.post(f"/api/auto/{sid}/publish", json={"privacy": "private"})
            if blocked.status_code == 200 or created:
                raise RuntimeError("Auto Create publish did not block an unapproved clip")
            a = ac.approve(sid)
            if a["originality"]["score"] < 50 or not a["originality"]["pass"]:
                raise RuntimeError(f"Auto Create originality gate did not pass at {a['originality']['score']}")
            ok = client.post(f"/api/auto/{sid}/publish", json={"privacy": "public", "made_for_kids": False})
            body = ok.get_json()
            if ok.status_code != 200 or not body.get("ok") or len(created) != 1:
                raise RuntimeError(f"approved Auto Create publish was not accepted: {ok.status_code} {body}")
            opts = created[0]["options"]
            if (created[0]["kind"] != "publish" or opts.get("auto_session") != sid or opts.get("filename") != "preview.mp4"
                    or opts.get("privacy") != "public" or "Retro Lab" not in opts.get("description", "")
                    or "Disclaimer" not in opts.get("description", "")):
                raise RuntimeError(f"Auto Create publish options are wrong: {opts}")
            if client.post(f"/api/auto/{sid}/publish", json={"privacy": "secret"}).status_code == 200:
                raise RuntimeError("Auto Create publish accepted an invalid privacy value")
            r = client.post(f"/api/auto/{sid}/voice", data="mode=tts", content_type="application/x-www-form-urlencoded")
            if r.status_code != 415:
                raise RuntimeError("Auto Create accepted a non-JSON voice request")
            if client.get(f"/api/auto/{sid}").status_code != 200:
                raise RuntimeError("Auto Create session GET failed")
            if spoken:
                raise RuntimeError("self-test reached the real upload path")
            return "grounded script/hooks, voice, mix+captions, metadata credit, retry-only-failed, approval gate, publish guard OK"
        finally:
            ac.transcribe, ac.list_tts_voices, ac._synthesize_tts = saved
            ya.status, app_module.jobs.create_job, app_module.jobs.start = saved_auth
            config.VIEWS_DIR, config.UPLOAD_DIR, config.OUTPUT_DIR, config.WORK_DIR = saved_dirs
            try:
                shutil.rmtree(root, ignore_errors=True)
            except OSError:
                pass
    check("Auto Create: grounded script, voice mix, captions, approval gate, retry", auto_create_tools)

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
