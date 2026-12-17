"""Background job that publishes one rendered clip to the connected YouTube channel."""
import re

import config
from services import jobs, youtube_auth

CLIP_FILE_RE = re.compile(r"^clip\d{1,3}_\d{1,6}-\d{1,6}_[0-9a-f]{6}\.mp4$")
ID_RE = re.compile(r"^[0-9a-f]{32}$")


def run_youtube_upload(job_id: str):
    job = jobs.get_job(job_id)
    opts = job["options"]
    upload_id, filename = opts.get("upload_id", ""), opts.get("filename", "")
    if not ID_RE.match(upload_id) or not CLIP_FILE_RE.match(filename):
        raise FileNotFoundError("That clip file is not valid.")
    path = config.OUTPUT_DIR / upload_id / filename
    if not path.is_file():
        raise FileNotFoundError("The rendered clip no longer exists. Render it again first.")

    jobs.update(job_id, status="running", message="Uploading the clip to YouTube...")
    jobs.update_stage(job_id, "youtube", status="running", progress=0.0, detail="contacting YouTube")

    def progress(fraction):
        jobs.update_stage(job_id, "youtube", progress=fraction, detail=f"{int(fraction * 100)}% sent")

    info = youtube_auth.upload_video(
        path, opts.get("title", "ClipForge clip"), opts.get("description", ""),
        privacy=opts.get("privacy", "private"), made_for_kids=bool(opts.get("made_for_kids")),
        on_progress=progress)

    jobs.update_stage(job_id, "youtube", status="done", progress=1.0, detail=f"{info['privacy']} · {info['url']}")
    jobs.update(job_id, status="completed", result={"youtube": info},
                message=f"Uploaded to YouTube ({info['privacy']}). {info['url']}")
