"""Tiny in-memory job tracker. The browser polls it to show REAL progress."""
import threading
import time
import traceback
import uuid

_JOBS = {}
_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()   # only one heavy job runs at a time (CPU friendly)

STAGES = [
    ("info",       "Reading video information",     True),
    ("audio",      "Extracting audio",              True),
    ("transcribe", "Transcribing speech",           True),
    ("detect",     "Detecting interesting moments", True),
    ("rank",       "Ranking potential clips",       True),
    ("ai",         "Picking viral moments with AI", True),
    ("prepare",    "Preparing video segments",      True),
]
FINISHED = ("completed", "failed", "cancelled")


class JobCancelled(Exception):
    """Raised inside a running job when the user pressed Cancel."""


def create_job(upload_id: str, options: dict, stages=None, kind="job", client_token=None) -> dict:
    job = {
        "id": uuid.uuid4().hex, "upload_id": upload_id, "options": options, "kind": kind,
        "client_token": client_token,
        "status": "queued", "message": "Waiting to start...", "error": None, "cancel": False,
        "created": time.time(), "started": None, "result": {},
        "stages": [{"key": s[0], "label": s[1], "available": s[2],
                    "weight": max(0.01, float(s[3])) if len(s) > 3 else 1.0,
                    "progress": 0.0, "status": "pending" if s[2] else "unavailable", "detail": ""}
                   for s in (stages or STAGES)],
    }
    with _LOCK:
        _prune()
        _JOBS[job["id"]] = job
    return job


def _prune(max_age=24 * 3600):
    cutoff = time.time() - max_age
    for jid in [j for j, v in _JOBS.items() if v["created"] < cutoff]:
        del _JOBS[jid]


def get_job(job_id: str):
    with _LOCK:
        job = _JOBS.get(job_id)
        return _snapshot(job) if job else None


def find_by_token(token: str):
    """Newest job created for a browser-generated request token, or None.

    The browser saves the token before sending its request, so after a reload it
    can still find the job even if the response with the job ID never arrived.
    """
    if not token:
        return None
    with _LOCK:
        matches = [j for j in _JOBS.values() if j.get("client_token") == token]
        if not matches:
            return None
        return _snapshot(max(matches, key=lambda j: j["created"]))


def active_for_upload(upload_id: str) -> bool:
    """True when this upload has any queued or running job (of any kind)."""
    with _LOCK:
        return any(j["upload_id"] == upload_id and j["status"] not in FINISHED for j in _JOBS.values())


def _overall(job):
    done = [s for s in job["stages"] if s["available"]]
    total = sum(s.get("weight", 1.0) for s in done)
    if not done or total <= 0:
        return 0.0
    return round(sum(s["progress"] * s.get("weight", 1.0) for s in done) / total, 3)


def _eta(job):
    """Rough time left, from progress made so far. Weighted stages make this fair for renders."""
    if job["status"] != "running" or not job.get("started"):
        return None
    progress = _overall(job)
    elapsed = time.time() - job["started"]
    if progress < 0.05 or progress >= 0.99 or elapsed < 5:
        return None
    return int(min(4 * 3600, max(1, elapsed * (1 - progress) / progress)))


def _snapshot(job):
    return {"id": job["id"], "kind": job.get("kind", "job"), "upload_id": job["upload_id"],
            "status": job["status"], "message": job["message"], "error": job["error"],
            "stages": [dict(s) for s in job["stages"]], "available_progress": _overall(job),
            "eta_seconds": _eta(job), "created": job["created"], "result": job["result"],
            "options": job["options"]}


def active():
    """Jobs that are still queued or running, oldest first."""
    with _LOCK:
        out = [{"id": j["id"], "kind": j.get("kind", "job"), "upload_id": j["upload_id"],
                "status": j["status"], "message": j["message"], "error": j["error"],
                "available_progress": _overall(j), "eta_seconds": _eta(j), "created": j["created"],
                "cancellable": j.get("kind") != "publish"}
               for j in _JOBS.values() if j["status"] not in FINISHED]
    out.sort(key=lambda j: j["created"])
    return out


def update(job_id, **fields):
    with _LOCK:
        job = _JOBS[job_id]
        if fields.get("status") == "running" and not job.get("started"):
            job["started"] = time.time()
        for k, v in fields.items():
            if k in ("status", "message", "error"):
                job[k] = v
        if "result" in fields:
            job["result"].update(fields["result"])


def update_stage(job_id, key, status=None, progress=None, detail=None):
    """Update a stage. If the user cancelled, any progress update stops the job (raises JobCancelled)."""
    with _LOCK:
        job = _JOBS[job_id]
        if progress is not None and job["cancel"]:
            raise JobCancelled()
        for s in job["stages"]:
            if s["key"] == key:
                if status is not None:
                    s["status"] = status
                if progress is not None:
                    s["progress"] = round(max(0.0, min(1.0, progress)), 3)
                if detail is not None:
                    s["detail"] = detail


def cancel(job_id) -> bool:
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job or job["status"] in FINISHED:
            return False
        job["cancel"] = True
        job["message"] = "Cancelling..."
        return True


def any_active() -> bool:
    with _LOCK:
        return any(j["status"] not in FINISHED for j in _JOBS.values())


def start(job_id, target):
    """Run target(job_id) in a background thread; any crash becomes a visible failure."""
    def runner():
        acquired = False
        try:
            if not _RUN_LOCK.acquire(blocking=False):
                update(job_id, message="Waiting for another job to finish...")
                _RUN_LOCK.acquire()
            acquired = True
            with _LOCK:
                if _JOBS[job_id]["cancel"]:
                    raise JobCancelled()
            target(job_id)
        except JobCancelled:
            update(job_id, status="cancelled", message="Cancelled. Nothing more will be processed.")
        except Exception as exc:  # show the real problem to the user
            print(f"[job {job_id[:8]}] failed: {exc}")
            if not isinstance(exc, (RuntimeError, ValueError, FileNotFoundError)):
                traceback.print_exc()  # unexpected bug: show full details
            update(job_id, status="failed", message="Processing failed.", error=str(exc))
        finally:
            if acquired:
                _RUN_LOCK.release()
    threading.Thread(target=runner, daemon=True).start()
