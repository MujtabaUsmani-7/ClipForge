"""Background job: download a YouTube link, then run the normal ClipForge pipeline.

The user must confirm ownership/permission on the page before this job is created.
The downloaded file is stored exactly like a normal upload, so preview, editing,
rendering, re-ranking and YouTube publishing all keep working.
"""
from __future__ import annotations

import json
import time

import config
from services import jobs, youtube_captions, youtube_fetch
from services.pipeline import run_pipeline
from services.transcription import save_transcript
from services.video_processor import probe_video


def run_youtube_pipeline(job_id: str):
    job = jobs.get_job(job_id)
    if job is None:
        raise RuntimeError("The job no longer exists. Please try again.")
    opts = job["options"]
    upload_id = opts["upload_id"]

    jobs.update(job_id, status="running", message="Downloading the video from YouTube...")
    jobs.update_stage(job_id, "download", status="running", progress=0.0,
                      detail="contacting YouTube")

    def progress(fraction, detail=""):
        jobs.update_stage(job_id, "download", progress=fraction, detail=detail)

    try:
        result = youtube_fetch.download(opts["video_id"], upload_id, on_progress=progress,
                                        max_height=youtube_fetch.analysis_height(opts.get("download_quality", 480)))
    except youtube_fetch.Cancelled:
        raise jobs.JobCancelled()

    # Validate the downloaded file exactly like an uploaded one. If the user
    # cancelled in the meantime, remove the download instead of leaving it behind.
    try:
        meta = probe_video(result["path"])
        jobs.update_stage(job_id, "download", status="done", progress=1.0,
                          detail=f"{meta['width']}×{meta['height']} · {meta['duration']:.0f}s · "
                                 f"{result['path'].stat().st_size / 1024 / 1024:.0f} MB")
    except Exception:
        youtube_fetch.cleanup(upload_id)
        raise

    attr = opts.get("attribution") or {}
    title = attr.get("title") or result.get("title") or "YouTube video"
    info = {
        "upload_id": upload_id,
        "original_name": f"{title}"[:200],
        "size_bytes": result["path"].stat().st_size,
        "uploaded_at": time.time(),
        "video": meta,
        "source": "youtube",
        "source_url": opts.get("source_url") or result.get("webpage_url"),
        "creator": attr.get("creator") or "",
        "title": title,
        # Remember that this source was chosen from the Creative Commons finder,
        # so regenerated/extra clips keep the licence wording after a reload.
        "license": attr.get("license") or "",
        "source_video_id": opts.get("video_id") or "",
    }
    (config.UPLOAD_DIR / f"{upload_id}.json").write_text(json.dumps(info), encoding="utf-8")
    jobs.update(job_id, result={"upload": {**info, "preview_url": f"/media/uploads/{upload_id}"}},
                message="Downloaded. Checking YouTube captions...")

    # Try YouTube's captions first: they are much faster than local speech
    # recognition. If there are none, the pipeline transcribes with Whisper.
    work = config.WORK_DIR / upload_id
    work.mkdir(parents=True, exist_ok=True)
    jobs.update_stage(job_id, "transcribe", status="running", progress=0.05,
                      detail="trying YouTube captions")
    captions = None
    try:
        captions = youtube_captions.fetch(opts["video_id"], work, opts.get("language") or "")
    except Exception as exc:                      # best effort only
        print(f"[captions] could not read YouTube captions: {exc}")
    if captions:
        save_transcript(work / "transcript.json", captions)
        jobs.update_stage(job_id, "transcribe", status="done", progress=1.0,
                          detail="YouTube captions (no transcription needed)")
        jobs.update(job_id, message="Using YouTube captions. Analysing the video...")
    else:
        jobs.update_stage(job_id, "transcribe", status="pending", progress=0.0,
                          detail="no captions; local transcription will run")
        jobs.update(job_id, message="Downloaded. Analysing the video...")

    # Run the normal analysis/ranking pipeline on the downloaded file.
    run_pipeline(job_id)
