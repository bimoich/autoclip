"""
YouTube Direct Upload publisher via YouTube Data API v3 (OAuth 2.0 + resumable upload).

Design & 2026 YouTube Data API v3 rules:
- `videos.insert` uses the dedicated "Video Uploads" quota bucket:
  1 unit/call, default 100 uploads/day and 100/minute per project.
- Unaudited projects are no longer forced to private (private-lock lifted Nov 2, 2026);
  default `privacyStatus` is `public` when unspecified.
- Service accounts are NOT supported by YouTube Data API v3 (`NoLinkedYouTubeAccount`);
  uses OAuth 2.0 installed-app / desktop flow with loopback redirect (`http://127.0.0.1:<port>/callback`).
- Resumable upload protocol (`uploadType=resumable`): chunks in multiples of 256 KB,
  handles `308 Resume Incomplete` and resumes from the last confirmed byte on transient errors.
- Multi-channel support: stores per-channel refresh tokens in `<data_dir>/youtube_direct.json`
  (0600 permissions) with active channel selection and per-publish override via `extra.youtube_channel_id`.
- Scheduled publish: sets `status.publishAt` (RFC 3339) + `status.privacyStatus = "private"`.
  YouTube has no dedicated cancel-schedule endpoint, so `cancel_scheduled()` deletes the
  scheduled video via `videos.delete` and marks the local record as `cancelled`.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import requests

from backend.services.platform_strategy import default_strategy_for_transport
from backend.services.publish_common import (
    PublishJobStore,
    clear_secret_json,
    publisher_user_agent,
    read_secret_json,
    write_secret_json,
)
from backend.services.upload_post_publisher import (
    YOUTUBE_TITLE_LIMIT,
    _write_record,
    mask_key,
    records_dir,
)

logger = logging.getLogger(__name__)

CONFIG_FILENAME = "youtube_direct.json"
QUOTA_FILENAME = "youtube_direct_quota.json"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"

# Minimal scopes: youtube.upload for videos.insert; youtube.force-ssl for
# channels.list(mine=true), thumbnails.set, playlistItems.insert, and videos.delete.
OAUTH_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
)

DAILY_UPLOAD_LIMIT = 100
YOUTUBE_DESCRIPTION_LIMIT = 5000
CHUNK_UNIT_BYTES = 256 * 1024  # 256 KB required by YouTube resumable upload protocol
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB (32 * 256 KB)
MAX_CHUNK_RETRIES = 4
VALID_PRIVACY_STATUSES = ("public", "private", "unlisted")

_QUOTA_LOCK = threading.Lock()
_OAUTH_LOCK = threading.Lock()
_OAUTH_SESSIONS: dict[str, dict[str, Any]] = {}


class YouTubePublishError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        payload: Any = None,
        error_reason: str | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload
        self.error_reason = error_reason


@dataclass
class YouTubeConfig:
    client_id: str = ""
    client_secret: str = ""
    refresh_token: str = ""
    channel_id: str = ""
    channel_title: str = ""
    channels: list[dict[str, str]] = field(default_factory=list)
    source: str = "none"  # env / file / none

    @property
    def has_oauth_client(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def configured(self) -> bool:
        return bool(
            self.client_id
            and self.client_secret
            and (self.refresh_token or any(c.get("refresh_token") for c in self.channels))
        )

    def resolve_channel(self, channel_id: str | None = None) -> tuple[str, str, str]:
        """Return (channel_id, channel_title, refresh_token) for the requested or active channel."""
        target = (channel_id or "").strip()
        if target:
            for ch in self.channels:
                if ch.get("channel_id") == target and ch.get("refresh_token"):
                    return (
                        str(ch["channel_id"]),
                        str(ch.get("channel_title") or ""),
                        str(ch["refresh_token"]),
                    )
            if self.channel_id == target and self.refresh_token:
                return self.channel_id, self.channel_title, self.refresh_token
            raise YouTubePublishError(
                f"Channel YouTube '{target}' tidak ditemukan. Hubungkan channel tersebut di Settings terlebih dahulu.",
                status_code=400,
            )
        if self.refresh_token:
            return self.channel_id, self.channel_title, self.refresh_token
        for ch in self.channels:
            if ch.get("refresh_token"):
                return (
                    str(ch.get("channel_id") or ""),
                    str(ch.get("channel_title") or ""),
                    str(ch["refresh_token"]),
                )
        raise YouTubePublishError(
            "YouTube Direct belum terhubung. Hubungkan channel YouTube di Settings → Publish terlebih dahulu.",
            status_code=400,
        )

    def public(self) -> dict[str, Any]:
        public_channels = [
            {
                "channel_id": str(c.get("channel_id") or ""),
                "channel_title": str(c.get("channel_title") or ""),
            }
            for c in self.channels
            if c.get("channel_id")
        ]
        if self.channel_id and not any(c["channel_id"] == self.channel_id for c in public_channels):
            public_channels.insert(
                0,
                {"channel_id": self.channel_id, "channel_title": self.channel_title},
            )
        return {
            "configured": self.configured,
            "has_oauth_client": self.has_oauth_client,
            "source": self.source,
            "client_id_masked": mask_key(self.client_id),
            "client_secret_masked": mask_key(self.client_secret),
            "channel_id": self.channel_id,
            "channel_title": self.channel_title,
            "channels": public_channels,
            "daily_quota": get_daily_quota_status(),
        }


def config_path() -> Path:
    from backend.core.path_utils import get_data_directory

    return get_data_directory() / CONFIG_FILENAME


def quota_path() -> Path:
    from backend.core.path_utils import get_data_directory

    return get_data_directory() / QUOTA_FILENAME


def _pacific_today_str(now: datetime | None = None) -> str:
    """Return current date in America/Los_Angeles (YouTube quota resets at 00:00 Pacific)."""
    current = now or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo

        return current.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        try:
            import pytz

            return current.astimezone(pytz.timezone("America/Los_Angeles")).strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            return current.astimezone(timezone(timedelta(hours=-8))).strftime("%Y-%m-%d")


def get_daily_quota_status(now: datetime | None = None) -> dict[str, Any]:
    today = _pacific_today_str(now)
    with _QUOTA_LOCK:
        data = read_secret_json(quota_path())
        count = int(data.get("count") or 0) if data.get("date") == today else 0
    return {
        "date": today,
        "count": count,
        "limit": DAILY_UPLOAD_LIMIT,
        "remaining": max(0, DAILY_UPLOAD_LIMIT - count),
    }


def _check_daily_quota(now: datetime | None = None) -> dict[str, Any]:
    status = get_daily_quota_status(now=now)
    if status["count"] >= status["limit"]:
        raise YouTubePublishError(
            "Kuota upload YouTube hari ini habis (100/hari), reset 00:00 Pacific.",
            status_code=429,
            error_reason="quotaExceeded",
        )
    return status


def _increment_daily_quota(now: datetime | None = None) -> dict[str, Any]:
    today = _pacific_today_str(now)
    with _QUOTA_LOCK:
        path = quota_path()
        data = read_secret_json(path)
        count = int(data.get("count") or 0) if data.get("date") == today else 0
        count += 1
        write_secret_json(path, {"date": today, "count": count})
    return {
        "date": today,
        "count": count,
        "limit": DAILY_UPLOAD_LIMIT,
        "remaining": max(0, DAILY_UPLOAD_LIMIT - count),
    }


def _normalize_channels(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("channel_id") or "").strip()
        token = str(item.get("refresh_token") or "").strip()
        title = str(item.get("channel_title") or "").strip()
        if not cid or not token or cid in seen:
            continue
        seen.add(cid)
        out.append({"channel_id": cid, "channel_title": title, "refresh_token": token})
    return out


def load_config() -> YouTubeConfig:
    """Environment variables override youtube_direct.json."""
    env_cid = (os.getenv("YOUTUBE_OAUTH_CLIENT_ID") or "").strip()
    env_csec = (os.getenv("YOUTUBE_OAUTH_CLIENT_SECRET") or "").strip()
    env_rtok = (os.getenv("YOUTUBE_OAUTH_REFRESH_TOKEN") or "").strip()
    env_ch_id = (os.getenv("YOUTUBE_CHANNEL_ID") or "").strip()
    env_ch_title = (os.getenv("YOUTUBE_CHANNEL_TITLE") or "").strip()

    data = read_secret_json(config_path())
    file_cid = str(data.get("client_id") or "").strip()
    file_csec = str(data.get("client_secret") or "").strip()
    file_channels = _normalize_channels(data.get("channels"))
    file_active_id = str(data.get("active_channel_id") or data.get("channel_id") or "").strip()
    file_active_title = str(data.get("channel_title") or "").strip()
    file_rtok = str(data.get("refresh_token") or "").strip()

    if file_channels:
        active = next((c for c in file_channels if c["channel_id"] == file_active_id), None) or file_channels[0]
        file_active_id = active["channel_id"]
        file_active_title = active["channel_title"]
        file_rtok = active["refresh_token"]
    elif file_rtok and file_active_id:
        file_channels = [{
            "channel_id": file_active_id,
            "channel_title": file_active_title,
            "refresh_token": file_rtok,
        }]

    if env_cid and env_csec and env_rtok:
        channels = list(file_channels)
        ch_id = env_ch_id or file_active_id or "env_default"
        ch_title = env_ch_title or file_active_title or "YouTube (env)"
        if not any(c["channel_id"] == ch_id for c in channels):
            channels.insert(0, {"channel_id": ch_id, "channel_title": ch_title, "refresh_token": env_rtok})
        return YouTubeConfig(
            client_id=env_cid,
            client_secret=env_csec,
            refresh_token=env_rtok,
            channel_id=ch_id,
            channel_title=ch_title,
            channels=channels,
            source="env",
        )

    client_id = env_cid or file_cid
    client_secret = env_csec or file_csec
    source = "file" if (file_cid or file_csec or file_rtok or file_channels) else "none"
    return YouTubeConfig(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=file_rtok,
        channel_id=file_active_id,
        channel_title=file_active_title,
        channels=file_channels,
        source=source,
    )


def save_config(
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    refresh_token: str | None = None,
    channel_id: str | None = None,
    channel_title: str | None = None,
    active_channel_id: str | None = None,
) -> YouTubeConfig:
    """Persist YouTube Direct config to youtube_direct.json (0600). None fields keep existing values."""
    current = read_secret_json(config_path())
    if client_id is not None:
        current["client_id"] = client_id.strip()
    if client_secret is not None:
        current["client_secret"] = client_secret.strip()

    channels = _normalize_channels(current.get("channels"))
    if refresh_token is not None:
        rtok = refresh_token.strip()
        cid = (channel_id or current.get("active_channel_id") or current.get("channel_id") or "default").strip()
        ctitle = (channel_title or "").strip()
        if rtok:
            updated = False
            for ch in channels:
                if ch["channel_id"] == cid:
                    ch["refresh_token"] = rtok
                    if ctitle:
                        ch["channel_title"] = ctitle
                    updated = True
                    break
            if not updated:
                channels.append({"channel_id": cid, "channel_title": ctitle, "refresh_token": rtok})
            current["active_channel_id"] = cid
            current["channel_id"] = cid
            current["channel_title"] = ctitle
            current["refresh_token"] = rtok

    if active_channel_id is not None:
        target = active_channel_id.strip()
        match = next((c for c in channels if c["channel_id"] == target), None)
        if not match:
            raise YouTubePublishError(f"Channel YouTube '{target}' tidak ditemukan.", status_code=404)
        current["active_channel_id"] = match["channel_id"]
        current["channel_id"] = match["channel_id"]
        current["channel_title"] = match["channel_title"]
        current["refresh_token"] = match["refresh_token"]

    current["channels"] = channels
    write_secret_json(config_path(), current)
    return load_config()


def remove_channel(channel_id: str) -> YouTubeConfig:
    """Remove a single channel from youtube_direct.json, keeping OAuth client credentials."""
    target = (channel_id or "").strip()
    current = read_secret_json(config_path())
    channels = [c for c in _normalize_channels(current.get("channels")) if c["channel_id"] != target]
    current["channels"] = channels
    if channels:
        if current.get("active_channel_id") == target or current.get("channel_id") == target:
            first = channels[0]
            current["active_channel_id"] = first["channel_id"]
            current["channel_id"] = first["channel_id"]
            current["channel_title"] = first["channel_title"]
            current["refresh_token"] = first["refresh_token"]
    else:
        current.pop("active_channel_id", None)
        current.pop("channel_id", None)
        current.pop("channel_title", None)
        current.pop("refresh_token", None)
    write_secret_json(config_path(), current)
    return load_config()


def clear_config() -> None:
    clear_secret_json(config_path())


def _extract_google_error(payload: Any) -> tuple[str | None, str | None]:
    """Return (reason, message) from a Google API or OAuth error JSON payload."""
    if not isinstance(payload, dict):
        return None, None
    err = payload.get("error")
    if isinstance(err, dict):
        errors = err.get("errors")
        reason = None
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            reason = str(errors[0].get("reason") or "") or None
        msg = str(err.get("message") or "") or None
        return reason, msg
    if isinstance(err, str):
        desc = payload.get("error_description")
        return err, str(desc or err)
    return None, None


def _raise_for_google_response(resp: Any, what: str) -> dict[str, Any]:
    try:
        payload = resp.json() if (getattr(resp, "text", "") or "").strip() else {}
    except ValueError:
        payload = {"raw": (getattr(resp, "text", "") or "")[:500]}

    status = int(resp.status_code)
    if 200 <= status < 300:
        return payload if isinstance(payload, dict) else {"data": payload}

    reason, msg = _extract_google_error(payload)
    if status == 401 or reason in {"invalid_grant", "authError", "unauthorized"}:
        raise YouTubePublishError(
            f"{what} gagal: token YouTube kedaluwarsa atau tidak valid. "
            "Hubungkan ulang channel YouTube Anda di Settings → Publish.",
            status_code=401,
            payload=payload,
            error_reason=reason or "authError",
        )
    if reason == "quotaExceeded" or status == 429:
        raise YouTubePublishError(
            "Kuota upload YouTube hari ini habis (100/hari), reset 00:00 Pacific.",
            status_code=status,
            payload=payload,
            error_reason=reason or "quotaExceeded",
        )
    if reason == "uploadLimitExceeded":
        raise YouTubePublishError(
            "Batas upload harian channel YouTube tercapai (uploadLimitExceeded). "
            "Coba lagi besok atau kurangi volume upload harian.",
            status_code=status,
            payload=payload,
            error_reason=reason,
        )
    if reason in {"youtubeSignupRequired", "NoLinkedYouTubeAccount"}:
        raise YouTubePublishError(
            "Akun Google ini belum memiliki channel YouTube aktif. "
            "Buat channel di youtube.com lalu hubungkan ulang.",
            status_code=status,
            payload=payload,
            error_reason=reason,
        )
    detail = msg or (json.dumps(payload, ensure_ascii=False)[:300] if payload else f"HTTP {status}")
    raise YouTubePublishError(
        f"{what} gagal (HTTP {status}): {detail}",
        status_code=status,
        payload=payload,
        error_reason=reason,
    )


def refresh_access_token(
    config: YouTubeConfig | None = None,
    *,
    channel_id: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Exchange stored refresh_token for a fresh OAuth 2.0 access_token."""
    cfg = config or load_config()
    if not cfg.has_oauth_client:
        raise YouTubePublishError(
            "Client ID dan Client Secret OAuth YouTube belum dikonfigurasi.",
            status_code=400,
        )
    resolved_cid, resolved_title, refresh_token = cfg.resolve_channel(channel_id)
    http = session or requests.Session()
    resp = http.post(
        GOOGLE_TOKEN_URL,
        headers={"User-Agent": publisher_user_agent()},
        data={
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    data = _raise_for_google_response(resp, "Refresh token YouTube")
    access_token = str(data.get("access_token") or "").strip()
    if not access_token:
        raise YouTubePublishError(
            "Respons OAuth Google tidak menyertakan access_token. Hubungkan ulang channel YouTube.",
            status_code=401,
            payload=data,
        )
    return {
        "access_token": access_token,
        "expires_in": int(data.get("expires_in") or 3600),
        "channel_id": resolved_cid,
        "channel_title": resolved_title,
    }


def get_channel_info(
    access_token: str,
    *,
    session: requests.Session | None = None,
) -> dict[str, str]:
    """Fetch authenticated user's YouTube channel via channels.list(mine=true)."""
    http = session or requests.Session()
    resp = http.get(
        f"{YOUTUBE_API_BASE}/channels",
        params={"part": "snippet", "mine": "true"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": publisher_user_agent(),
        },
        timeout=30,
    )
    data = _raise_for_google_response(resp, "Ambil info channel YouTube")
    items = data.get("items") or []
    if not items or not isinstance(items[0], dict):
        raise YouTubePublishError(
            "Akun Google ini belum memiliki channel YouTube. Buat channel di youtube.com lalu coba lagi.",
            status_code=404,
            payload=data,
        )
    first = items[0]
    snippet = first.get("snippet") or {}
    return {
        "channel_id": str(first.get("id") or "").strip(),
        "channel_title": str(snippet.get("title") or "").strip(),
    }


def exchange_auth_code(
    code: str,
    redirect_uri: str,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    code_verifier: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Exchange OAuth authorization code for refresh_token, fetch channel info, and save config."""
    cfg = load_config()
    cid = (client_id or cfg.client_id).strip()
    csec = (client_secret or cfg.client_secret).strip()
    if not cid or not csec:
        raise YouTubePublishError(
            "Client ID dan Client Secret OAuth YouTube wajib diisi sebelum menukar kode OAuth.",
            status_code=400,
        )
    form: dict[str, str] = {
        "code": code.strip(),
        "client_id": cid,
        "client_secret": csec,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        form["code_verifier"] = code_verifier

    http = session or requests.Session()
    resp = http.post(
        GOOGLE_TOKEN_URL,
        headers={"User-Agent": publisher_user_agent()},
        data=form,
        timeout=30,
    )
    token_data = _raise_for_google_response(resp, "Tukar kode OAuth YouTube")
    access_token = str(token_data.get("access_token") or "").strip()
    refresh_token = str(token_data.get("refresh_token") or "").strip()
    if not access_token:
        raise YouTubePublishError("Google OAuth tidak mengembalikan access_token.", status_code=401)
    if not refresh_token:
        raise YouTubePublishError(
            "Google OAuth tidak mengembalikan refresh_token. "
            "Cabut akses aplikasi di myaccount.google.com/permissions lalu hubungkan ulang.",
            status_code=400,
        )

    channel = get_channel_info(access_token, session=http)
    saved = save_config(
        client_id=cid,
        client_secret=csec,
        refresh_token=refresh_token,
        channel_id=channel["channel_id"],
        channel_title=channel["channel_title"],
    )
    return {
        "ok": True,
        "channel_id": channel["channel_id"],
        "channel_title": channel["channel_title"],
        "config": saved.public(),
    }


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def start_auth_flow(
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    start_local_server: bool = True,
) -> dict[str, Any]:
    """Start OAuth 2.0 installed-app flow with loopback redirect on a random localhost port."""
    cfg = load_config()
    cid = (client_id or cfg.client_id).strip()
    csec = (client_secret or cfg.client_secret).strip()
    if not cid or not csec:
        raise YouTubePublishError(
            "Isi Google OAuth Client ID dan Client Secret terlebih dahulu.",
            status_code=400,
        )

    # Persist client credentials so subsequent refreshes/callbacks have them
    if client_id is not None or client_secret is not None:
        save_config(client_id=cid, client_secret=csec)

    session_id = secrets.token_hex(16)
    state = secrets.token_urlsafe(24)
    code_verifier, code_challenge = _pkce_pair()

    server: HTTPServer | None = None
    if start_local_server:
        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = parse_qs(parsed.query)
                recv_state = (qs.get("state") or [""])[0]
                code = (qs.get("code") or [""])[0]
                err = (qs.get("error") or [""])[0]

                with _OAUTH_LOCK:
                    sess = _OAUTH_SESSIONS.get(session_id)

                if not sess or recv_state != state:
                    self._send_html(400, "Invalid OAuth state. Please retry from AutoClip.")
                    return
                if err or not code:
                    msg = f"OAuth dibatalkan atau gagal: {err or 'missing code'}"
                    with _OAUTH_LOCK:
                        sess["status"] = "failed"
                        sess["error"] = msg
                    self._send_html(400, html.escape(msg))
                    return
                try:
                    result = exchange_auth_code(
                        code,
                        sess["redirect_uri"],
                        client_id=cid,
                        client_secret=csec,
                        code_verifier=code_verifier,
                    )
                    with _OAUTH_LOCK:
                        sess["status"] = "completed"
                        sess["channel_id"] = result["channel_id"]
                        sess["channel_title"] = result["channel_title"]
                    self._send_html(
                        200,
                        f"YouTube channel <b>{html.escape(result['channel_title'])}</b> berhasil terhubung! "
                        "Anda dapat menutup tab ini dan kembali ke AutoClip.",
                    )
                except Exception as exc:  # noqa: BLE001
                    with _OAUTH_LOCK:
                        sess["status"] = "failed"
                        sess["error"] = str(exc)
                    self._send_html(500, f"Gagal menghubungkan YouTube: {html.escape(str(exc))}")

            def _send_html(self, status_code: int, body: str) -> None:
                page = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    "<title>AutoClip YouTube Auth</title></head>"
                    "<body style='font-family:sans-serif;padding:32px;max-width:520px;margin:auto'>"
                    f"<p>{body}</p></body></html>"
                ).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

        server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        server.timeout = 1.0
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"
    else:
        redirect_uri = "http://127.0.0.1/callback"

    params = {
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(OAUTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent select_account",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{GOOGLE_AUTH_URL}?{urlencode(params)}"
    expires_at = time.time() + 300.0

    with _OAUTH_LOCK:
        _OAUTH_SESSIONS[session_id] = {
            "session_id": session_id,
            "status": "pending",
            "auth_url": auth_url,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_verifier": code_verifier,
            "expires_at": expires_at,
            "channel_id": "",
            "channel_title": "",
            "error": None,
        }

    if server is not None:
        def _serve_until_done() -> None:
            try:
                while time.time() < expires_at:
                    with _OAUTH_LOCK:
                        cur = _OAUTH_SESSIONS.get(session_id)
                        if not cur or cur.get("status") != "pending":
                            break
                    server.handle_request()
            finally:
                try:
                    server.server_close()
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_serve_until_done, daemon=True, name=f"yt-oauth-{session_id[:8]}").start()

    return {
        "ok": True,
        "session_id": session_id,
        "auth_url": auth_url,
        "redirect_uri": redirect_uri,
        "expires_in": 300,
    }


def poll_auth_flow(session_id: str) -> dict[str, Any]:
    with _OAUTH_LOCK:
        sess = _OAUTH_SESSIONS.get(session_id)
        if not sess:
            raise YouTubePublishError("Sesi OAuth YouTube tidak ditemukan atau sudah kedaluwarsa.", status_code=404)
        if sess["status"] == "pending" and time.time() >= float(sess["expires_at"]):
            sess["status"] = "expired"
        return {
            "ok": sess["status"] != "failed",
            "session_id": session_id,
            "status": sess["status"],
            "channel_id": sess.get("channel_id") or "",
            "channel_title": sess.get("channel_title") or "",
            "error": sess.get("error"),
        }


def complete_auth_callback(session_id: str, code: str, state: str | None = None) -> dict[str, Any]:
    """Complete OAuth flow via API callback endpoint (fallback if loopback redirect isn't used)."""
    with _OAUTH_LOCK:
        sess = _OAUTH_SESSIONS.get(session_id)
        if not sess:
            raise YouTubePublishError("Sesi OAuth YouTube tidak ditemukan.", status_code=404)
        if state and state != sess["state"]:
            raise YouTubePublishError("OAuth state tidak cocok.", status_code=400)
        redirect_uri = sess["redirect_uri"]
        code_verifier = sess["code_verifier"]

    result = exchange_auth_code(code, redirect_uri, code_verifier=code_verifier)
    with _OAUTH_LOCK:
        sess["status"] = "completed"
        sess["channel_id"] = result["channel_id"]
        sess["channel_title"] = result["channel_title"]
    return result


def _to_rfc3339(scheduled_date: str, tz_name: str | None = None) -> str:
    """Convert ISO-8601 scheduled_date + optional IANA timezone into RFC 3339."""
    raw = scheduled_date.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        if tz_name:
            try:
                from zoneinfo import ZoneInfo

                dt = dt.replace(tzinfo=ZoneInfo(tz_name.strip()))
            except Exception:  # noqa: BLE001
                # Windows has no system IANA database without the tzdata package; pytz bundles its own.
                try:
                    import pytz

                    dt = pytz.timezone(tz_name.strip()).localize(dt)
                except Exception as exc:  # noqa: BLE001
                    raise YouTubePublishError(f"Timezone tidak valid: {tz_name}", status_code=400) from exc
        else:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


@dataclass
class YouTubePublishRequest:
    project_id: str
    clip_id: str
    platforms: list[str] = field(default_factory=lambda: ["youtube"])
    preset: str | None = None
    output_variant_id: str | None = None
    title: str | None = None
    description: str | None = None
    subtitles: bool = True
    title_card: bool = True
    scheduled_date: str | None = None
    timezone: str | None = None
    visibility: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


_HASHTAG_LINE_RE = re.compile(r"^(?:#\S+(?:\s+#\S+)*)$")
_SOURCE_LINE_RE = re.compile(r"^(?:sumber|source)\s*[:：]\s*(.*)$", re.IGNORECASE)
_INLINE_SOURCE_TAIL_RE = re.compile(r"\s+(?:sumber|source)\s*[:：]\s*([^\n]+)$", re.IGNORECASE)
_GENERIC_PROJECT_NAMES = {"smart editing", "智能剪辑", "untitled", "new project"}


def _clean_source_title(value: str | None) -> str:
    text = (value or "").strip()
    return "" if text.lower() in _GENERIC_PROJECT_NAMES else text


def _load_project_source_meta(project_id: str) -> tuple[str, str]:
    """Best-effort lookup of (source_title, source_url) from the Project table."""
    try:
        from backend.core.database import SessionLocal
        from backend.models.project import Project

        db = SessionLocal()
        try:
            proj = db.query(Project).filter(Project.id == project_id).first()
            if not proj:
                return "", ""
            meta = proj.project_metadata if isinstance(proj.project_metadata, dict) else {}
            cfg = proj.processing_config if isinstance(proj.processing_config, dict) else {}
            source_url = str(
                meta.get("source_url")
                or cfg.get("source_url")
                or getattr(proj, "source_url", "")
                or ""
            ).strip()
            source_title = (
                _clean_source_title(meta.get("video_title"))
                or _clean_source_title(meta.get("source_title"))
                or _clean_source_title(meta.get("title"))
                or _clean_source_title(getattr(proj, "name", ""))
            )
            return source_title, source_url
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        return "", ""


def format_youtube_description(
    description: str | None,
    *,
    tags: list[str] | None = None,
    source_title: str | None = None,
    source_url: str | None = None,
) -> str:
    """Format YouTube description as: body, blank line, Sumber + URL, blank line, #hashtags."""
    raw = (description or "").replace("\r\n", "\n").strip()
    lines = raw.split("\n") if raw else []

    # Extract trailing pure-hashtag lines so hashtags always sit at the bottom.
    hashtag_lines: list[str] = []
    while lines:
        last = lines[-1].strip()
        if not last:
            lines.pop()
            continue
        if _HASHTAG_LINE_RE.match(last):
            hashtag_lines.insert(0, last)
            lines.pop()
            continue
        break

    if not hashtag_lines and tags:
        clean_tags = [re.sub(r"^#+", "", str(t).strip()) for t in tags if str(t).strip()]
        if clean_tags:
            hashtag_lines.append(" ".join(f"#{t}" for t in clean_tags))

    body = "\n".join(lines).strip()
    clean_url = (source_url or "").strip()
    clean_title = _clean_source_title(source_title)

    source_block = ""
    if clean_url and clean_url not in body:
        # If body already ends with a "Sumber: ..." / "Source: ..." line without a URL,
        # prefer its real video title and replace it with the formatted Sumber + URL block.
        body_lines = body.split("\n") if body else []
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        if body_lines:
            last_line = body_lines[-1].strip()
            match = _SOURCE_LINE_RE.match(last_line)
            if match:
                existing_title = _clean_source_title(match.group(1))
                if existing_title:
                    clean_title = existing_title
                body_lines.pop()
                body = "\n".join(body_lines).strip()
            else:
                inline_match = _INLINE_SOURCE_TAIL_RE.search(body_lines[-1])
                if inline_match:
                    existing_title = _clean_source_title(inline_match.group(1))
                    if existing_title:
                        clean_title = existing_title
                    body_lines[-1] = body_lines[-1][:inline_match.start()].rstrip()
                    body = "\n".join(body_lines).strip()
        source_block = f"Sumber: {clean_title}\n{clean_url}" if clean_title else f"Sumber:\n{clean_url}"

    hashtag_block = "\n".join(hashtag_lines).strip()
    parts = [p for p in (body, source_block, hashtag_block) if p]
    return "\n\n".join(parts)[:YOUTUBE_DESCRIPTION_LIMIT]


def build_video_metadata(
    *,
    title: str,
    description: str | None = None,
    scheduled_date: str | None = None,
    tz_name: str | None = None,
    visibility: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Map AutoClip publish fields to YouTube Data API v3 `videos.insert` body."""
    ex = dict(extra or {})
    clean_title = (title or "").strip()[:YOUTUBE_TITLE_LIMIT]
    if not clean_title:
        raise YouTubePublishError("Judul video YouTube tidak boleh kosong.", status_code=400)

    snippet: dict[str, Any] = {
        "title": clean_title,
        "description": (description or "").strip()[:YOUTUBE_DESCRIPTION_LIMIT],
    }
    if ex.get("category_id"):
        snippet["categoryId"] = str(ex["category_id"]).strip()
    tags = ex.get("tags")
    if isinstance(tags, list):
        clean_tags = [str(tag).strip() for tag in tags if str(tag).strip()]
        if clean_tags:
            snippet["tags"] = clean_tags

    status: dict[str, Any] = {}
    if scheduled_date and scheduled_date.strip():
        # YouTube requires privacyStatus="private" when publishAt is set.
        status["publishAt"] = _to_rfc3339(scheduled_date, tz_name)
        status["privacyStatus"] = "private"
    else:
        raw_privacy = str(ex.get("privacyStatus") or visibility or "public").strip().lower()
        if raw_privacy not in VALID_PRIVACY_STATUSES:
            raise YouTubePublishError(
                f"privacyStatus tidak valid: {raw_privacy} (pilih: {', '.join(VALID_PRIVACY_STATUSES)})",
                status_code=400,
            )
        status["privacyStatus"] = raw_privacy

    if "made_for_kids" in ex and ex["made_for_kids"] is not None:
        status["selfDeclaredMadeForKids"] = bool(ex["made_for_kids"])

    return {"snippet": snippet, "status": status}


def _parse_range_end(range_header: str | None) -> int | None:
    """Parse `Range: bytes=0-1048575` header from a 308 Resume Incomplete response."""
    if not range_header:
        return None
    text = range_header.strip()
    if "=" in text:
        text = text.split("=", 1)[1]
    if "-" not in text:
        return None
    try:
        return int(text.split("-", 1)[1].strip())
    except ValueError:
        return None


def _resumable_upload_file(
    *,
    video_path: Path,
    metadata: dict[str, Any],
    access_token: str,
    http_client: Any | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Callable[[int, int], None] | None = None,
    max_retries: int = MAX_CHUNK_RETRIES,
) -> dict[str, Any]:
    """Upload a video file using YouTube Data API v3 resumable upload protocol."""
    if not video_path.exists() or video_path.stat().st_size <= 0:
        raise FileNotFoundError(f"File video tidak ditemukan atau kosong: {video_path}")

    total_bytes = video_path.stat().st_size
    effective_chunk = max(CHUNK_UNIT_BYTES, (chunk_size // CHUNK_UNIT_BYTES) * CHUNK_UNIT_BYTES)

    owns_client = http_client is None
    client = http_client or httpx.Client(
        timeout=httpx.Timeout(connect=30.0, write=300.0, read=300.0, pool=30.0),
        follow_redirects=False,
    )
    try:
        # 1. Initiate resumable upload session
        init_resp = client.post(
            f"{YOUTUBE_UPLOAD_BASE}/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(total_bytes),
                "X-Upload-Content-Type": "video/mp4",
                "User-Agent": publisher_user_agent(),
            },
            json=metadata,
        )
        _raise_for_google_response(init_resp, "Inisiasi upload YouTube")
        upload_url = init_resp.headers.get("Location") or init_resp.headers.get("location")
        if not upload_url:
            raise YouTubePublishError("YouTube tidak mengembalikan header Location untuk resumable upload.")

        # 2. Stream chunks with 308 resume handling
        offset = 0
        retries = 0
        with video_path.open("rb") as fh:
            while offset < total_bytes:
                fh.seek(offset)
                chunk = fh.read(effective_chunk)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                try:
                    resp = client.put(
                        upload_url,
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Content-Type": "video/mp4",
                            "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {offset}-{end}/{total_bytes}",
                            "User-Agent": publisher_user_agent(),
                        },
                        content=chunk,
                    )
                except (httpx.RequestError, requests.RequestException) as exc:
                    retries += 1
                    if retries > max_retries:
                        raise YouTubePublishError(
                            f"Koneksi terputus saat upload ke YouTube setelah {max_retries} percobaan: {exc}"
                        ) from exc
                    # Query server for last confirmed byte
                    offset = _query_resume_offset(client, upload_url, access_token, total_bytes, offset)
                    continue

                if resp.status_code in (200, 201):
                    if on_progress:
                        on_progress(total_bytes, total_bytes)
                    return _raise_for_google_response(resp, "Upload video YouTube")

                if resp.status_code == 308:
                    retries = 0
                    confirmed_end = _parse_range_end(resp.headers.get("Range") or resp.headers.get("range"))
                    offset = (confirmed_end + 1) if confirmed_end is not None else (end + 1)
                    if on_progress:
                        on_progress(min(offset, total_bytes), total_bytes)
                    continue

                if resp.status_code >= 500:
                    retries += 1
                    if retries > max_retries:
                        _raise_for_google_response(resp, "Upload chunk YouTube")
                    offset = _query_resume_offset(client, upload_url, access_token, total_bytes, offset)
                    continue

                # 4xx errors (401, 403 quotaExceeded, 400, etc.) — do not retry blindly
                _raise_for_google_response(resp, "Upload video YouTube")

        raise YouTubePublishError("Upload YouTube selesai tanpa respons video_id dari server.")
    finally:
        if owns_client:
            client.close()


def _query_resume_offset(
    client: Any,
    upload_url: str,
    access_token: str,
    total_bytes: int,
    fallback_offset: int,
) -> int:
    """Query YouTube resumable session with `Content-Range: bytes */{total}` to find last confirmed byte."""
    try:
        probe = client.put(
            upload_url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Length": "0",
                "Content-Range": f"bytes */{total_bytes}",
                "User-Agent": publisher_user_agent(),
            },
            content=b"",
        )
        if probe.status_code == 308:
            confirmed = _parse_range_end(probe.headers.get("Range") or probe.headers.get("range"))
            return (confirmed + 1) if confirmed is not None else 0
    except Exception:  # noqa: BLE001
        pass
    return fallback_offset


def _set_thumbnail(
    video_id: str,
    cover_file: Path,
    access_token: str,
    *,
    session: requests.Session | None = None,
) -> None:
    if not cover_file.exists() or cover_file.stat().st_size <= 0:
        return
    http = session or requests.Session()
    resp = http.post(
        f"{YOUTUBE_UPLOAD_BASE}/thumbnails/set",
        params={"videoId": video_id, "uploadType": "media"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "image/jpeg",
            "User-Agent": publisher_user_agent(),
        },
        data=cover_file.read_bytes(),
        timeout=60,
    )
    _raise_for_google_response(resp, "Pasang thumbnail YouTube")


def _add_to_playlist(
    video_id: str,
    playlist_id: str,
    access_token: str,
    *,
    session: requests.Session | None = None,
) -> None:
    http = session or requests.Session()
    resp = http.post(
        f"{YOUTUBE_API_BASE}/playlistItems",
        params={"part": "snippet"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": publisher_user_agent(),
        },
        json={
            "snippet": {
                "playlistId": playlist_id.strip(),
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }
        },
        timeout=30,
    )
    _raise_for_google_response(resp, "Tambah video ke playlist YouTube")


def _resolve_cover_file(
    project_id: str,
    clip_id: str,
    extra: dict[str, Any],
    *,
    variant_cover: Path | None = None,
) -> Path | None:
    explicit = extra.get("cover_path")
    if isinstance(explicit, str) and explicit.strip():
        p = Path(explicit.strip())
        if p.exists() and p.stat().st_size > 0:
            return p
    if variant_cover is not None and variant_cover.exists() and variant_cover.stat().st_size > 0:
        return variant_cover
    try:
        from backend.services import cover as cover_svc

        # Prefer vertical ("douyin") cover first for YouTube Shorts, then landscape ("bilibili")
        for plat in ("douyin", "bilibili"):
            p = cover_svc.cover_path(project_id, clip_id, plat)
            if p.exists() and p.stat().st_size > 0:
                return p
    except Exception:  # noqa: BLE001
        pass
    return None


def upload_video(
    req: YouTubePublishRequest,
    *,
    config: YouTubeConfig | None = None,
    session: requests.Session | None = None,
    http_client: Any | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Export (or reuse variant) and upload a clip directly to YouTube via Data API v3."""
    from backend.services.publish_export import ExportRequest, export_clip, load_clip_meta

    cfg = config or load_config()
    if not cfg.configured:
        raise YouTubePublishError(
            "YouTube Direct belum dikonfigurasi. Hubungkan channel YouTube di Settings → Publish.",
            status_code=400,
        )

    _check_daily_quota()

    extra = dict(req.extra or {})
    target_channel_id = str(extra.get("youtube_channel_id") or "").strip() or None
    preset = req.preset or "shorts"
    variant_cover: Path | None = None

    if req.output_variant_id:
        from backend.services.studio import publish_kit
        from backend.services.studio.publishing import output_variant_meta

        clip = output_variant_meta(req.project_id, req.output_variant_id)
        if clip.get("studio_job_id") and clip.get("strategy_id"):
            try:
                vc_path, _ = publish_kit.cover_file(
                    req.project_id,
                    clip["studio_job_id"],
                    clip["strategy_id"],
                    req.output_variant_id,
                )
                variant_cover = Path(vc_path) if vc_path else None
            except Exception:  # noqa: BLE001
                variant_cover = None
        export: dict[str, Any] = {
            "ok": True,
            "path": clip["video_path"],
            "preset": clip["strategy_id"],
            "warnings": clip.get("warnings") or [],
        }
    else:
        clip = load_clip_meta(req.project_id, req.clip_id)
        export = export_clip(
            ExportRequest(
                project_id=req.project_id,
                clip_id=req.clip_id,
                preset=preset,
                subtitles=req.subtitles,
                title_card=req.title_card,
            )
        )

    post = clip.get("post") or {}
    description = req.description
    if not description and post:
        from backend.services.studio.publish_kit import caption_text

        description = caption_text({
            "description": post.get("description", ""),
            "tags": post.get("tags", []),
        }) or ""
    if description is None:
        description = str(clip.get("description") or "")

    source_title, source_url = _load_project_source_meta(req.project_id)
    description = format_youtube_description(
        description,
        tags=post.get("tags") if isinstance(post.get("tags"), list) else None,
        source_title=source_title,
        source_url=source_url,
    )

    title = (
        req.title
        or post.get("title")
        or clip.get("generated_title")
        or clip.get("title")
        or clip.get("outline")
        or f"Clip {req.clip_id}"
    ).strip()

    metadata = build_video_metadata(
        title=title,
        description=description,
        scheduled_date=req.scheduled_date,
        tz_name=req.timezone,
        visibility=req.visibility,
        extra=extra,
    )
    video_path = Path(export["path"])

    token_info = refresh_access_token(cfg, channel_id=target_channel_id, session=session)
    access_token = token_info["access_token"]
    resolved_channel_id = token_info["channel_id"]
    resolved_channel_title = token_info["channel_title"]

    insert_resp = _resumable_upload_file(
        video_path=video_path,
        metadata=metadata,
        access_token=access_token,
        http_client=http_client,
        chunk_size=chunk_size,
        on_progress=on_progress,
    )
    video_id = str(insert_resp.get("id") or "").strip()
    if not video_id:
        raise YouTubePublishError("YouTube tidak mengembalikan video_id sesudah upload.", payload=insert_resp)

    quota_after = _increment_daily_quota()
    warnings: list[str] = list(export.get("warnings") or [])

    # Best-effort thumbnail upload
    cover_file = _resolve_cover_file(req.project_id, req.clip_id, extra, variant_cover=variant_cover)
    thumbnail_set = False
    if cover_file is not None:
        try:
            _set_thumbnail(video_id, cover_file, access_token, session=session)
            thumbnail_set = True
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Thumbnail gagal dipasang: {exc}")

    # Best-effort playlist insertion
    playlist_id = str(extra.get("playlist_id") or "").strip()
    playlist_added = False
    if playlist_id:
        try:
            _add_to_playlist(video_id, playlist_id, access_token, session=session)
            playlist_added = True
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Gagal menambahkan ke playlist: {exc}")

    video_url = f"https://www.youtube.com/watch?v={video_id}"
    request_id = f"yt_{video_id}"
    status_label = "scheduled" if req.scheduled_date else "completed"
    strategy_id = clip.get("strategy_id") or default_strategy_for_transport(["youtube"]).id

    results = [{
        "platform": "youtube",
        "success": True,
        "status": status_label,
        "url": video_url,
        "message": None,
        "error": None,
        "skipped": False,
        "fallback_to_inbox": False,
    }]
    record = {
        "request_id": request_id,
        "provider": "youtube_direct",
        "video_id": video_id,
        "url": video_url,
        "channel_id": resolved_channel_id,
        "channel_title": resolved_channel_title,
        "project_id": req.project_id,
        "clip_id": req.clip_id,
        "platforms": ["youtube"],
        "title": metadata["snippet"]["title"],
        "preset": export.get("preset"),
        "strategy_id": strategy_id,
        "path": str(video_path),
        **({"output_variant_id": req.output_variant_id} if req.output_variant_id else {}),
        **({"studio_job_id": clip["studio_job_id"], "revision": clip["revision"]} if clip.get("source_type") == "studio" else {}),
        "scheduled_date": req.scheduled_date,
        "privacy_status": metadata["status"]["privacyStatus"],
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "status": status_label,
        "results": results,
        "thumbnail_set": thumbnail_set,
        "playlist_added": playlist_added,
    }
    _write_record(req.project_id, record)

    return {
        "ok": True,
        "provider": "youtube_direct",
        "request_id": request_id,
        "video_id": video_id,
        "url": video_url,
        "channel_id": resolved_channel_id,
        "channel_title": resolved_channel_title,
        "project_id": req.project_id,
        "clip_id": req.clip_id,
        "platforms": ["youtube"],
        "title": metadata["snippet"]["title"],
        "preset": export.get("preset"),
        "strategy_id": strategy_id,
        "path": str(video_path),
        "status": status_label,
        "privacy_status": metadata["status"]["privacyStatus"],
        "thumbnail_set": thumbnail_set,
        "playlist_added": playlist_added,
        "warnings": warnings,
        "daily_quota": quota_after,
        "results": results,
    }


def cancel_scheduled(
    project_id: str,
    request_id: str,
    *,
    config: YouTubeConfig | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Cancel a scheduled YouTube video by deleting it via `videos.delete`.

    YouTube Data API v3 has no dedicated cancel-schedule endpoint; deleting the
    scheduled (private) video removes it cleanly and marks the local record cancelled.
    """
    path = records_dir(project_id) / f"{request_id}.json"
    if not path.exists():
        raise YouTubePublishError(f"Record publish YouTube '{request_id}' tidak ditemukan.", status_code=404)
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("status") == "cancelled":
        return {"ok": True, "request_id": request_id, "video_id": record.get("video_id"), "status": "cancelled"}

    video_id = str(record.get("video_id") or "").strip()
    if not video_id and request_id.startswith("yt_"):
        video_id = request_id[3:]
    if not video_id:
        raise YouTubePublishError("Record tidak memiliki video_id YouTube.", status_code=400)

    cfg = config or load_config()
    token_info = refresh_access_token(cfg, channel_id=record.get("channel_id"), session=session)
    http = session or requests.Session()
    resp = http.delete(
        f"{YOUTUBE_API_BASE}/videos",
        params={"id": video_id},
        headers={
            "Authorization": f"Bearer {token_info['access_token']}",
            "User-Agent": publisher_user_agent(),
        },
        timeout=30,
    )
    _raise_for_google_response(resp, "Batalkan jadwal video YouTube")

    record["status"] = "cancelled"
    record["cancelled_at"] = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "ok": True,
        "request_id": request_id,
        "video_id": video_id,
        "status": "cancelled",
        "message": "Video terjadwal YouTube berhasil dibatalkan dan dihapus.",
    }


_job_store = PublishJobStore(subdir="publish_jobs", file_prefix="yt_", provider="youtube_direct")
_jobs = _job_store.jobs
_jobs_lock = _job_store.lock
_remember_job = _job_store.remember
_read_job = _job_store.read


def start_publish(req: YouTubePublishRequest) -> dict[str, Any]:
    return _job_store.start(req, _run_job, _remember_job, "youtube-direct")


def _run_job(job_id: str, req: YouTubePublishRequest) -> None:
    job = _read_job(job_id) or {
        "job_id": job_id,
        "provider": "youtube_direct",
        "project_id": req.project_id,
        "clip_id": req.clip_id,
    }
    job.update(status="running", stage="export", progress=0, bytes_uploaded=0, total_bytes=0)
    _remember_job(job, suppress_disk_error=True)

    def _on_progress(uploaded: int, total: int) -> None:
        pct = int((uploaded / total) * 100) if total > 0 else 0
        job.update(
            status="running",
            stage="upload",
            progress=min(100, max(0, pct)),
            bytes_uploaded=uploaded,
            total_bytes=total,
        )
        _remember_job(job, suppress_disk_error=True)

    try:
        result = upload_video(req, on_progress=_on_progress)
        job.update(
            status="completed",
            stage="completed",
            progress=100,
            request_id=result["request_id"],
            video_id=result["video_id"],
            url=result["url"],
            channel_id=result["channel_id"],
            channel_title=result["channel_title"],
            results=result["results"],
            warning="; ".join(result["warnings"]) if result.get("warnings") else None,
            result=result,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("YouTube Direct publish failed")
        job.update(status="failed", error=str(exc)[:500])
    _remember_job(job, suppress_disk_error=True)


def get_publish_job(job_id: str) -> dict[str, Any] | None:
    job, _ = _job_store.get_with_restart_guard(
        job_id,
        _read_job,
        _remember_job,
        require_provider=True,
        suppress_disk_error=True,
    )
    return job
