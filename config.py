"""Central settings for the project. Change values here, not inside app.py."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"     # original videos uploaded by the user
OUTPUT_DIR = BASE_DIR / "outputs"     # finished clips (Phase 4)
WORK_DIR = BASE_DIR / "work"          # temporary files per video (extracted audio, etc.)
VIEWS_DIR = BASE_DIR / "views"        # Views Engine: series settings + commentary recordings
SECRETS_DIR = BASE_DIR / "secrets"    # OAuth tokens and AI keys (never served to the browser)

# Maximum upload size (2 GB). Lower this if your computer has little disk space.
MAX_UPLOAD_MB = 2048
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

# Video formats we accept. FFmpeg verifies the real content after upload.
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}

# Longest video we will process (in hours) and shortest (in seconds).
MAX_VIDEO_HOURS = 6
MIN_VIDEO_SECONDS = 10

# Files/folders older than this are deleted automatically.
FILE_MAX_AGE_HOURS = 24

# FFmpeg location. Leave as None to auto-detect (PATH, then the local "ffmpeg" folder).
# Or set the environment variable FFMPEG_DIR to a folder holding ffmpeg and ffprobe.
FFMPEG_DIR = os.environ.get("FFMPEG_DIR")
LOCAL_FFMPEG_DIRS = [BASE_DIR / "ffmpeg", BASE_DIR / "ffmpeg" / "bin"]

HOST = "127.0.0.1"
PORT = 5000
DEBUG = False   # keep False: debug mode exposes developer tools


def ensure_folders():
    for folder in (UPLOAD_DIR, OUTPUT_DIR, WORK_DIR, VIEWS_DIR, SECRETS_DIR):
        folder.mkdir(exist_ok=True)

# ---------------------------------------------------------------- Phase 3: analysis
# Speech model size. Bigger = more accurate but slower and a bigger first download.
#   "tiny" ~75 MB (fastest)   "base" ~145 MB (good default)   "small" ~480 MB (more accurate)
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base")
# "auto" uses an NVIDIA GPU when one is available, otherwise the CPU.
# Set "cpu" or "cuda" to force a device.
WHISPER_DEVICE = os.environ.get("WHISPER_DEVICE", "auto")
WHISPER_COMPUTE_TYPE = os.environ.get("WHISPER_COMPUTE_TYPE", "int8")   # fastest on normal CPUs
WHISPER_LANGUAGE = None         # None = detect automatically. Or set "en", "ur", "hi", "es", ...

# Rendering: use a hardware H.264 encoder when one works, otherwise libx264.
# Set HARDWARE_ENCODING=off to always use software encoding.
HARDWARE_ENCODING = os.environ.get("HARDWARE_ENCODING", "auto").strip().lower()
# Small, limited pool so two clips can render at once without freezing the PC.
RENDER_WORKERS = max(1, min(3, int(os.environ.get("RENDER_WORKERS", "2") or 2)))

ANALYSIS_GRID_SECONDS = 0.5     # audio signals are measured every half second

# ---------------------------------------------------------------- Phase 5
OPEN_BROWSER = True      # open the website automatically when the app starts

# ---------------------------------------------------------------- YouTube (optional)
# Create an OAuth "Web application" client in Google Cloud, enable "YouTube Data API v3",
# and add this exact redirect URI:  http://127.0.0.1:5000/oauth/youtube/callback
# You can set the two values here, in the environment, or put Google's downloaded
# client_secret.json in this folder. Nothing is required unless you connect YouTube.
YOUTUBE_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET") or os.environ.get("GOOGLE_CLIENT_SECRET")
YOUTUBE_CLIENT_SECRET_FILE = BASE_DIR / "client_secret.json"
YOUTUBE_TOKEN_FILE = SECRETS_DIR / "youtube_token.json"
YOUTUBE_REDIRECT_PATH = "/oauth/youtube/callback"
YOUTUBE_SCOPES = [
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.upload",
    # Optional: lets the monetisation tracker read watch hours and subscribers gained per video.
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
# Optional: a YouTube Data API v3 key used only for the Creative Commons finder.
# A connected YouTube account with read permission works too; the key is an
# alternative when you do not want to connect an account for searching.
YOUTUBE_API_KEY = (os.environ.get("YOUTUBE_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()

# ---------------------------------------------------------------- Viral AI picker (optional)
# Off by default. Use a free local Ollama model or any OpenAI-compatible service.
# Keys are stored in secrets/ and never sent back to the browser.
AI_SETTINGS_FILE = SECRETS_DIR / "ai_settings.json"
AI_DEFAULT_MODEL = "llama3.1"
