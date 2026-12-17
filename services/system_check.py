"""Start-up self check: tells a beginner exactly what is missing and how to fix it."""
import importlib.metadata
import importlib.util
import shutil
import sys

import config
from services.framing import CASCADE_FILE, DNN_MODEL, DNN_PROTO
from services.video_processor import check_ffmpeg

PACKAGES = [("flask", "Flask"), ("numpy", "numpy"), ("cv2", "opencv-python"), ("faster_whisper", "faster-whisper")]


def run_system_check() -> dict:
    problems, notes = [], []
    py = sys.version_info
    if (py.major, py.minor) >= (3, 13):
        problems.append(f"You are using Python {py.major}.{py.minor}. Some packages do not work yet. "
                        "Please use Python 3.12 (see the README).")
    packages = {}
    for module, pip_name in PACKAGES:
        ok = importlib.util.find_spec(module) is not None
        version = None
        if ok:
            try:
                version = importlib.metadata.version(pip_name)
            except importlib.metadata.PackageNotFoundError:
                pass
        packages[pip_name] = {"installed": ok, "version": version}
        if not ok:
            problems.append(f"The package '{pip_name}' is missing. Run: pip install -r requirements.txt")
    ff = check_ffmpeg()
    if not ff["ok"]:
        problems.append(ff["error"])
    elif shutil.which("ffmpeg") is None and not ff["ffmpeg_path"]:
        notes.append("FFmpeg found.")
    missing = [f.name for f in (CASCADE_FILE, DNN_PROTO, DNN_MODEL) if not f.exists()]
    if missing:
        problems.append("Face-detector files are missing from the models folder: " + ", ".join(missing))
    free_gb = round(shutil.disk_usage(config.BASE_DIR).free / 1024 ** 3, 1)
    if free_gb < 5:
        problems.append(f"Only {free_gb} GB of disk space is free. Videos and clips need several GB.")
    return {"ok": not problems, "problems": problems, "python": f"{py.major}.{py.minor}.{py.micro}",
            "packages": packages, "ffmpeg": ff, "free_gb": free_gb}


def print_report(report: dict):
    print("\n  ---- ClipForge system check ----")
    print(f"  Python {report['python']}")
    for name, info in report["packages"].items():
        print(f"  {'OK     ' if info['installed'] else 'MISSING'} {name} {info['version'] or ''}")
    print(f"  {'OK     ' if report['ffmpeg']['ok'] else 'MISSING'} FFmpeg {report['ffmpeg'].get('version') or ''}")
    print(f"  Free disk space: {report['free_gb']} GB")
    for p in report["problems"]:
        print(f"  !! {p}")
    print("  --------------------------------\n")
