"""Optional YouTube connection: Google OAuth 2.0 + YouTube Data API v3.

Uses only the Python standard library, so no extra packages are needed.

What it does:
  * "Sign in with Google / YouTube" using the installed-app loopback flow
    (authorization code + PKCE, state check, offline refresh token).
  * Shows the connected channel's name and avatar.
  * Uploads a rendered MP4 as a YouTube video (resumable upload with real
    progress), using the credit/disclaimer description ClipForge builds.

Nothing here downloads videos from YouTube. The connection is only for the
user's own channel and their own uploaded/authorised footage.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import config

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://www.googleapis.com/youtube/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"

ANALYTICS_BASE = "https://youtubeanalytics.googleapis.com/v2/reports"
ANALYTICS_SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
_PENDING = {}
_PENDING_LOCK = threading.Lock()
_TOKEN_LOCK = threading.RLock()
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class YouTubeError(RuntimeError):
    """A clear message that can be shown to the user."""


# ------------------------------------------------------------------ credentials
def client_credentials() -> tuple:
    """Return (client_id, client_secret) from env or client_secret.json."""
    cid = (config.YOUTUBE_CLIENT_ID or "").strip()
    secret = (config.YOUTUBE_CLIENT_SECRET or "").strip()
    if cid and secret:
        return cid, secret
    path = Path(config.YOUTUBE_CLIENT_SECRET_FILE)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise YouTubeError(f"client_secret.json could not be read: {exc}")
        part = data.get("installed") or data.get("web") or data
        cid = str(part.get("client_id") or "").strip()
        secret = str(part.get("client_secret") or "").strip()
    return cid, secret


def is_configured() -> bool:
    try:
        cid, secret = client_credentials()
    except YouTubeError:
        return False
    return bool(cid and secret)


def default_redirect_uri(host_url: str) -> str:
    return host_url.rstrip("/") + config.YOUTUBE_REDIRECT_PATH


# ------------------------------------------------------------------ token storage
def _token_path() -> Path:
    return Path(config.YOUTUBE_TOKEN_FILE)


def _load_token():
    path = _token_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("access_token") else None
    except (OSError, ValueError):
        return None


def _save_token(token: dict):
    config.SECRETS_DIR.mkdir(exist_ok=True)
    path = _token_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(token, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def _form(url: str, fields: dict, timeout=30) -> dict:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
            message = parsed.get("error_description") or parsed.get("error") or body
        except ValueError:
            message = body
        raise YouTubeError(f"Google sign-in failed: {str(message)[:300]}")
    except urllib.error.URLError as exc:
        raise YouTubeError(f"Could not reach Google: {exc.reason}")
    try:
        return json.loads(raw)
    except ValueError:
        raise YouTubeError("Google returned an unexpected answer.")


# ------------------------------------------------------------------ OAuth flow
def auth_url(redirect_uri: str) -> str:
    if not is_configured():
        raise YouTubeError("YouTube is not configured yet. See 'Set up YouTube' on the page.")
    cid, _ = client_credentials()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    with _PENDING_LOCK:
        cutoff = time.time() - 900
        for key in [k for k, v in _PENDING.items() if v["created"] < cutoff]:
            _PENDING.pop(key, None)
        _PENDING[state] = {"verifier": verifier, "redirect": redirect_uri, "created": time.time()}
    params = {
        "client_id": cid, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(config.YOUTUBE_SCOPES), "access_type": "offline",
        "prompt": "consent", "include_granted_scopes": "true", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


def handle_callback(code: str, state: str) -> dict:
    if not code:
        raise YouTubeError("Google did not return an authorization code.")
    with _PENDING_LOCK:
        pending = _PENDING.pop(state or "", None)
    if not pending or pending["created"] < time.time() - 900:
        raise YouTubeError("This sign-in link expired or was not started here. Please press Connect YouTube again.")
    cid, client_secret = client_credentials()
    data = _form(TOKEN_URL, {
        "client_id": cid, "client_secret": client_secret,
        "code": code, "code_verifier": pending["verifier"],
        "grant_type": "authorization_code", "redirect_uri": pending["redirect"],
    })
    if not data.get("access_token"):
        raise YouTubeError("Google did not return an access token.")
    token = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60,
        "scope": data.get("scope", ""), "token_type": data.get("token_type", "Bearer"),
    }
    try:
        token["channel"] = _fetch_channel(token)
    except YouTubeError:
        token["channel"] = None
    _save_token(token)
    return status()


def _refresh(token: dict, force=False) -> dict:
    with _TOKEN_LOCK:
        token = dict(token or {})
        if not force and token.get("access_token") and float(token.get("expires_at", 0)) > time.time() + 30:
            return token
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise YouTubeError("YouTube needs you to reconnect your channel (no refresh token was saved).")
        cid, client_secret = client_credentials()
        data = _form(TOKEN_URL, {
            "client_id": cid, "client_secret": client_secret,
            "refresh_token": refresh_token, "grant_type": "refresh_token",
        })
        if not data.get("access_token"):
            raise YouTubeError("YouTube access expired. Please reconnect your channel.")
        token["access_token"] = data["access_token"]
        token["expires_at"] = time.time() + int(data.get("expires_in", 3600)) - 60
        token["scope"] = data.get("scope", token.get("scope", ""))
        if data.get("refresh_token"):
            token["refresh_token"] = data["refresh_token"]
        _save_token(token)
        return token


# ------------------------------------------------------------------ status
def _api_request(url: str, token: dict, payload=None, timeout=30, method=None):
    """Call the YouTube API, refreshing once if the access token is rejected."""
    for attempt in (0, 1):
        headers = {"Authorization": f"Bearer {token['access_token']}", "Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method or ("POST" if data is not None else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code == 401 and attempt == 0:
                token = _refresh(token, force=True)
                continue
            raise YouTubeError(_api_error(exc.code, body))
        except urllib.error.URLError as exc:
            raise YouTubeError(f"Could not reach YouTube: {exc.reason}")
    raise YouTubeError("YouTube rejected the request.")


def _api_error(code: int, body: str) -> str:
    message = body
    try:
        parsed = json.loads(body)
        err = parsed.get("error")
        if isinstance(err, dict):
            message = err.get("message") or err.get("status") or body
        else:
            message = str(err or body)
    except ValueError:
        pass
    if code == 403 and "quota" in str(message).lower():
        return "YouTube's daily API quota is used up for this Google Cloud project. Try again tomorrow."
    if code == 401:
        return "YouTube access expired. Please reconnect your channel."
    return f"YouTube returned HTTP {code}: {str(message)[:300]}"


def api_get(resource: str, params: dict = None) -> dict:
    """GET a YouTube Data API v3 resource with the connected account.

    Used by the Creative Commons finder (read-only). The token is refreshed
    automatically and the access token is never returned to the browser.
    """
    token = _load_token()
    if token is None:
        raise YouTubeError("Connect your YouTube channel in Settings first.")
    try:
        token = _refresh(token)
    except YouTubeError:
        raise
    query = urllib.parse.urlencode(params or {})
    url = API_BASE + "/" + resource.lstrip("/") + ("?" + query if query else "")
    return _api_request(url, token)


def analytics_get(params: dict) -> dict:
    """Read a YouTube Analytics report for the connected channel (monetisation tracker)."""
    token = _load_token()
    if token is None:
        raise YouTubeError("Connect your YouTube channel in Settings first.")
    token = _refresh(token)
    url = ANALYTICS_BASE + "?" + urllib.parse.urlencode(params or {})
    return _api_request(url, token)


def _fetch_channel(token: dict):
    data = _api_request(API_BASE + "/channels?" + urllib.parse.urlencode(
        {"part": "snippet,statistics", "mine": "true"}), token)
    items = data.get("items") or []
    if not items:
        return None
    item = items[0]
    snippet = item.get("snippet") or {}
    stats = item.get("statistics") or {}
    thumbs = snippet.get("thumbnails") or {}
    return {
        "id": item.get("id", ""),
        "title": snippet.get("title", ""),
        "handle": snippet.get("customUrl", ""),
        "thumbnail": (thumbs.get("default") or {}).get("url", ""),
        "subscriber_count": stats.get("subscriberCount"),
        "video_count": stats.get("videoCount"),
    }


def status(fetch_channel=False) -> dict:
    base = {"configured": is_configured(), "connected": False, "channel": None,
            "scopes": [], "upload_allowed": False}
    if not base["configured"]:
        return base
    token = _load_token()
    if token is None:
        return base
    try:
        token = _refresh(token)
    except YouTubeError as exc:
        return {**base, "connected": False, "needs_reconnect": True,
                "error": str(exc), "scopes": token.get("scope", "").split()}
    if fetch_channel or not token.get("channel"):
        try:
            token["channel"] = _fetch_channel(token)
            _save_token(token)
        except YouTubeError as exc:
            token["channel_error"] = str(exc)
    scopes = token.get("scope", "").split()
    return {"configured": True, "connected": True, "channel": token.get("channel"),
            "channel_error": token.get("channel_error"), "scopes": scopes,
            "upload_allowed": "https://www.googleapis.com/auth/youtube.upload" in scopes}


def disconnect():
    try:
        _token_path().unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise YouTubeError(f"Could not remove the saved YouTube token: {exc}")
    return status()


# ------------------------------------------------------------------ upload
def _clean(value, limit, multiline=False):
    text = str(value or "")
    if multiline:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    else:
        text = CONTROL.sub(" ", text).replace("<", "").replace(">", "")
    return text.strip()[:limit]


def _put_chunk(location: str, chunk: bytes, offset: int, total: int, timeout=180):
    headers = {"Content-Length": str(len(chunk)), "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{total}",
               "Content-Type": "video/mp4"}
    req = urllib.request.Request(location, data=chunk, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        if exc.code == 308:                         # resumable upload: chunk accepted, more expected
            return 308, body
        exc.body = body                           # so the caller can show Google's message
        raise


def upload_video(path: Path, title: str, description: str, privacy="private",
                 made_for_kids=False, on_progress=None) -> dict:
    """Upload one MP4 with a resumable request. Returns id/url/title/privacy."""
    path = Path(path)
    if not path.is_file():
        raise YouTubeError("The rendered clip file no longer exists. Render it again first.")
    size = path.stat().st_size
    if size <= 0:
        raise YouTubeError("The rendered clip file is empty.")

    token = _load_token()
    if token is None:
        raise YouTubeError("Connect your YouTube channel first.")
    token = _refresh(token)

    title = _clean(title, 100) or "ClipForge clip"
    description = _clean(description, 4900, multiline=True)
    if privacy not in ("private", "unlisted", "public"):
        raise YouTubeError("Privacy must be private, unlisted or public.")

    body = {
        "snippet": {"title": title, "description": description, "categoryId": "22"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": bool(made_for_kids)},
    }
    headers = {
        "Authorization": f"Bearer {token['access_token']}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(size),
        "X-Upload-Content-Type": "video/mp4",
    }
    req = urllib.request.Request(UPLOAD_URL + "?uploadType=resumable&part=snippet,status",
                                 data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            location = resp.headers.get("Location")
    except urllib.error.HTTPError as exc:
        body_text = exc.read().decode("utf-8", "replace")
        if exc.code == 401:
            token = _refresh(token, force=True)
            headers["Authorization"] = f"Bearer {token['access_token']}"
            req = urllib.request.Request(UPLOAD_URL + "?uploadType=resumable&part=snippet,status",
                                         data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    location = resp.headers.get("Location")
            except urllib.error.HTTPError as exc2:
                raise YouTubeError(_api_error(exc2.code, exc2.read().decode("utf-8", "replace")))
        else:
            raise YouTubeError(_api_error(exc.code, body_text))
    except urllib.error.URLError as exc:
        raise YouTubeError(f"Could not reach YouTube: {exc.reason}")
    if not location:
        raise YouTubeError("YouTube did not return an upload address.")

    chunk_size = 4 * 1024 * 1024                  # multiple of 256 KB, as YouTube requires
    offset = 0
    result = None
    with path.open("rb") as fh:
        while offset < size:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            for attempt in range(5):
                try:
                    code, raw = _put_chunk(location, chunk, offset, size)
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code in (500, 502, 503, 504) and attempt < 4:
                        time.sleep(2 ** attempt)
                        continue
                    detail = getattr(exc, "body", b"") or b""
                    raise YouTubeError(_api_error(exc.code, detail.decode("utf-8", "replace")))
                except urllib.error.URLError:
                    if attempt < 4:
                        time.sleep(2 ** attempt)
                        continue
                    raise YouTubeError("The upload connection dropped. Check your internet and try again.")
            else:
                raise YouTubeError("YouTube kept failing the upload. Try again later.")
            offset += len(chunk)
            if code in (200, 201):
                try:
                    result = json.loads(raw.decode("utf-8", "replace")) if raw else {}
                except ValueError:
                    result = {}
                break
            if on_progress:
                on_progress(min(0.98, offset / size * 0.98))
    if on_progress:
        on_progress(1.0)
    if not result or not result.get("id"):
        raise YouTubeError("YouTube did not confirm the upload. Check YouTube Studio before trying again.")
    video_id = result["id"]
    return {"id": video_id, "url": f"https://youtu.be/{video_id}",
            "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
            "title": title, "privacy": privacy, "channel": (status().get("channel") or {}).get("title", "")}
