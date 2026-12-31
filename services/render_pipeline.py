"""Background job that renders the chosen clips into MP4 files."""
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import config
from services import commentary, jobs, youtube_fetch
from services.attribution import build_description
from services.clip_generator import needs_analysis, render_clip, resolve_camera
from services.framing import plan_framing
from services.highlight_detector import format_time
from services.subtitles import load_words
from services.video_processor import probe_video


def render_stages(clips):
    # Longer clips take longer to render, so their progress counts for more.
    return [(f"c{c['index']}", f"Clip {c['index']}: {format_time(c['start'])} – {format_time(c['end'])}", True,
             max(1.0, float(c["end"]) - float(c["start"])))
            for c in clips]


def _load_plans(work):
    """Speaker plans saved during analysis, so rendering does not scan the video again."""
    try:
        mtime = int((work / "analysis.json").stat().st_mtime)
    except OSError:
        mtime = 0
    try:
        saved = json.loads((work / "framing.json").read_text(encoding="utf-8"))
        if saved.get("version") == 1 and saved.get("analysis_mtime") == mtime:
            return saved.get("plans") or {}, mtime
    except (OSError, ValueError):
        pass
    return {}, mtime


def _save_plans(work, mtime, plans):
    try:
        (work / "framing.json").write_text(
            json.dumps({"version": 1, "analysis_mtime": mtime, "plans": plans}), encoding="utf-8")
    except OSError:
        pass


def _plan_key(clip):
    return f"{round(float(clip['start']), 2)}-{round(float(clip['end']), 2)}"


def _cached_plan(plans, lock, clip, fmt, cam, pan_style):
    """Return a matching saved plan, or None when the camera/settings changed."""
    with lock:
        entry = plans.get(_plan_key(clip))
    if not entry:
        return None
    if (entry.get("format") != fmt or entry.get("pan_style") != pan_style
            or abs(float(entry.get("zoom", 1.0)) - cam["zoom"]) > 1e-3):
        return None
    return entry.get("plan")


def run_render(job_id: str):
    from app import find_upload  # local import avoids a circular import at startup
    job = jobs.get_job(job_id)
    opts = job["options"]
    upload_id, fmt, attr = opts["upload_id"], opts["format"], opts["attribution"]
    video_path = find_upload(upload_id)
    if video_path is None:
        raise FileNotFoundError("The uploaded video no longer exists. Please upload it again.")
    meta = probe_video(video_path)
    work = config.WORK_DIR / upload_id
    work.mkdir(exist_ok=True)
    out_dir = config.OUTPUT_DIR / upload_id
    out_dir.mkdir(exist_ok=True)
    existing_outputs = {p.name for p in out_dir.glob("*.mp4")}   # keep earlier renders if this job is cancelled
    words = load_words(work / "transcript.json") if opts["subtitles"] else []
    sentences = []
    try:
        sentences = json.loads((work / "analysis.json").read_text(encoding="utf-8")).get("sentences") or []
    except (OSError, ValueError):
        pass

    jobs.update(job_id, status="running", message="Rendering clips...")
    rendered, warnings = [], []
    state_lock = threading.Lock()          # protects rendered/warnings for parallel workers
    plans, analysis_mtime = _load_plans(work)
    plan_lock = threading.Lock()
    if opts["subtitles"] and not words:
        warnings.append("No speech transcript was found, so clips are rendered without subtitles.")

    # For YouTube links, the analysis copy may be 480p. Re-download just the chosen
    # time range at high quality so the output is not an upscaled 480p crop.
    upload_meta = {}
    try:
        upload_meta = json.loads((config.UPLOAD_DIR / f"{upload_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    # Active Commentary studio recording for this source (voiceover or facecam).
    commentary_rec = commentary.active_for(upload_id, upload_meta)
    source_video_id = str(upload_meta.get("source_video_id") or "")
    if not source_video_id:
        match = re.search(r"(?:v=|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})",
                          str(upload_meta.get("source_url") or ""))
        source_video_id = match.group(1) if match else ""
    can_fetch_hq = bool(upload_meta.get("source") == "youtube" and source_video_id
                        and youtube_fetch.is_available()
                        and int(meta.get("height") or 0) < int(opts.get("quality") or 1080))

    def publish():
        with state_lock:
            snap = sorted(rendered, key=lambda r: r["index"])
            notes = list(warnings)
        jobs.update(job_id, result={"rendered": snap, "warnings": notes})

    def warn(text):
        with state_lock:
            warnings.append(text)
        publish()

    def render_one(clip):
        key = f"c{clip['index']}"
        jobs.update(job_id, message=f"Rendering clip {clip['index']}...")
        jobs.update_stage(job_id, key, status="running", progress=0.0, detail="preparing")
        plan = None
        cam = resolve_camera(clip.get("camera"), opts)
        render_path, render_meta = video_path, meta
        render_clip_data, render_words, render_sentences = clip, words, sentences
        source_note = ""

        if can_fetch_hq:
            try:
                section_dir = work / "sections"
                section_path = section_dir / (f"c{clip['index']}_{int(clip['start'])}_"
                                              f"{int(clip['end'])}_{int(opts['quality'])}.mp4")
                if not section_path.is_file() or section_path.stat().st_size < 1024:
                    jobs.update_stage(job_id, key, detail="downloading a high-quality section")
                    youtube_fetch.download_section(
                        source_video_id, clip["start"], clip["end"], section_path,
                        max_height=max(720, int(opts["quality"])),
                        on_progress=lambda f, k=key: jobs.update_stage(
                            job_id, k, progress=f * 0.35,
                            detail=f"downloading high-quality section {int(f * 100)}%"))
                sec_meta = probe_video(section_path, validate=False)
                if sec_meta.get("has_audio"):
                    offset = float(clip["start"])
                    clip_dur = min(sec_meta["duration"], float(clip["end"]) - offset)
                    if clip_dur > 0.5:
                        render_clip_data = {**clip, "start": 0.0, "end": clip_dur}
                        render_words = [{**w, "start": w["start"] - offset, "end": w["end"] - offset}
                                        for w in words]
                        render_sentences = [{**s, "start": s["start"] - offset, "end": s["end"] - offset}
                                            for s in sentences]
                        render_path, render_meta = section_path, sec_meta
                        source_note = "high-quality YouTube section"
            except youtube_fetch.Cancelled:
                raise jobs.JobCancelled()
            except Exception as exc:
                warn(f"Clip {clip['index']}: could not download a high-quality section "
                     f"({exc}); rendered from the analysis copy.")

        if needs_analysis(fmt, opts["reframe"], cam):
            pan_style = opts.get("pan_style", "natural")
            plan = _cached_plan(plans, plan_lock, clip, fmt, cam, pan_style)
            if plan is not None:
                jobs.update_stage(job_id, key, detail="using the saved speaker plan")
            else:
                jobs.update_stage(job_id, key, detail="finding the speaker")
                path_fps = min(render_meta.get("fps") or 25.0, 30.0)
                plan = plan_framing(render_path, render_clip_data["start"], render_clip_data["end"],
                                    render_meta["width"], render_meta["height"], fmt,
                                    zoom=cam["zoom"], path_fps=path_fps,
                                    pan_style=pan_style, sentences=render_sentences,
                                    stack_mode=(cam["mode"] == "stack"))
                with plan_lock:
                    plans[_plan_key(clip)] = {"format": fmt, "zoom": cam["zoom"], "pan_style": pan_style,
                                              "path_fps": path_fps, "plan": plan}
                    _save_plans(work, analysis_mtime, plans)

        token = uuid.uuid4().hex[:6]
        filename = f"clip{clip['index']}_{int(clip['start'])}-{int(clip['end'])}_{token}.mp4"
        description = build_description(attr, clip["start"], hook=clip.get("title") or "")
        metadata = {"title": (clip.get("title") or f"Clip {clip['index']} - {attr.get('title') or 'excerpt'}")[:120],
                    "artist": attr["creator"], "comment": description}
        info = render_clip(render_path, render_meta, render_clip_data, fmt, opts, render_words,
                           work, out_dir / filename, metadata,
                           on_progress=lambda f, k=key: jobs.update_stage(job_id, k, progress=f, detail=f"{int(f * 100)}%"),
                           plan=plan, commentary=commentary_rec)
        size_mb = round((out_dir / filename).stat().st_size / 1024 / 1024, 1)
        entry = {"index": clip["index"], "filename": filename, "size_mb": size_mb,
                 "width": info["width"], "height": info["height"], "source_note": source_note,
                 "commentary": info.get("commentary") or "",
                 "url": f"/media/outputs/{upload_id}/{filename}",
                 "download_url": f"/media/outputs/{upload_id}/{filename}?download=1",
                 "framing_note": info["geometry_note"], "encoder": info.get("encoder", "libx264"),
                 "subtitle_lines": info["subtitle_lines"], "camera_mode": info["geometry_mode"]}
        jobs.update_stage(job_id, key, status="done", progress=1.0, detail=f"{size_mb} MB")
        with state_lock:
            rendered.append(entry)
        publish()

    clips = list(opts["clips"])
    workers = max(1, min(int(config.RENDER_WORKERS or 1), len(clips) or 1))
    try:
        if workers == 1:
            for clip in clips:
                render_one(clip)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(render_one, clip): clip for clip in clips}
                for future in as_completed(futures):
                    clip = futures[future]
                    try:
                        future.result()
                    except jobs.JobCancelled:
                        for pending in futures:
                            pending.cancel()
                        raise
                    except Exception as exc:
                        jobs.update_stage(job_id, f"c{clip['index']}", status="failed", detail="failed")
                        warn(f"Clip {clip['index']} failed: {exc}")
                        print(f"[job {job_id[:8]}] clip {clip['index']} failed: {exc}")
    except jobs.JobCancelled:
        with state_lock:
            finished = {r["filename"] for r in rendered}
        current = {f"c{c['index']}" for c in clips}
        for stage in (jobs.get_job(job_id) or {}).get("stages", []):
            if stage["key"] in current and stage["status"] not in ("done", "failed"):
                jobs.update_stage(job_id, stage["key"], status="cancelled", detail="cancelled")
        for clip in clips:
            for path in out_dir.glob(f"clip{clip['index']}_*.mp4"):
                if path.name not in finished and path.name not in existing_outputs:
                    try:
                        path.unlink(missing_ok=True)      # remove half-written files from this job
                    except OSError:
                        pass                              # a stopping encoder still holds it; cleanup will remove it later
        raise

    if not rendered:
        raise RuntimeError("; ".join(warnings) or "No clips could be rendered.")
    final = sorted(rendered, key=lambda r: r["index"])
    jobs.update(job_id, status="completed", result={"rendered": final, "warnings": warnings},
                message=f"Rendered {len(final)} of {len(clips)} clips.")
