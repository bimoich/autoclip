"""
Lightweight ASGI middleware and persistent config for transport-agnostic Remote Access.

Enabled when AUTOCLIP_REMOTE_TOKEN is set (env var) or configured in
<data_dir>/remote_access.json (0600):
- Non-/api/ paths (SPA assets, /, /manifest.json, /health) and /api/v1/auth/pair,
  /api/v1/health pass through so the SPA can boot and pair.
- Direct local requests (Host in LOCAL_HOSTNAMES with no X-Forwarded-For or
  CF-Connecting-IP header) bypass auth so local Tauri desktop stays frictionless.
- All other /api/* requests (including /api/v1/remote-access/*) require either
  Authorization: Bearer <token> or cookie autoclip_remote_token matching the
  active token via hmac.compare_digest.
"""
from __future__ import annotations

import base64
import hmac
import io
import os
import secrets
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.core.api_auth import is_loopback_client
from backend.core.local_origin_guard import LOCAL_HOSTNAMES, _header, _hostname
from backend.core.path_utils import get_data_directory
from backend.services.publish_common import read_secret_json, write_secret_json

REMOTE_TOKEN_COOKIE = "autoclip_remote_token"
DEFAULT_REMOTE_PORT = 8000
_TRUTHY_VALUES = {"1", "true", "yes", "on"}
_PUBLIC_API_PATHS = {"/api/v1/auth/pair", "/api/v1/health", "/api/health"}


def get_remote_config_path() -> Path:
    return get_data_directory() / "remote_access.json"


def _normalize_port(value: Any, default: int = DEFAULT_REMOTE_PORT) -> int:
    try:
        port = int(value)
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return default


def _normalize_allowed_hosts(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value if str(v).strip()]
        return ", ".join(items)
    if isinstance(value, str):
        items = [v.strip() for v in value.split(",") if v.strip()]
        return ", ".join(items)
    return ""


def load_remote_config() -> dict[str, Any]:
    raw = read_secret_json(get_remote_config_path())
    return {
        "enabled": bool(raw.get("enabled", False)),
        "port": _normalize_port(raw.get("port"), DEFAULT_REMOTE_PORT),
        "allowed_hosts": _normalize_allowed_hosts(raw.get("allowed_hosts", "")),
        "public_url": str(raw.get("public_url") or "").strip(),
        "token": str(raw.get("token") or "").strip(),
    }


def save_remote_config(
    *,
    enabled: bool | None = None,
    port: int | None = None,
    allowed_hosts: str | None = None,
    public_url: str | None = None,
    rotate_token: bool = False,
) -> dict[str, Any]:
    cfg = load_remote_config()
    if enabled is not None:
        cfg["enabled"] = bool(enabled)
    if port is not None:
        cfg["port"] = _normalize_port(port, cfg["port"])
    if allowed_hosts is not None:
        cfg["allowed_hosts"] = _normalize_allowed_hosts(allowed_hosts)
    if public_url is not None:
        cfg["public_url"] = public_url.strip()

    if rotate_token or (cfg["enabled"] and not cfg["token"]):
        cfg["token"] = secrets.token_urlsafe(24)

    write_secret_json(get_remote_config_path(), cfg)
    return cfg


def is_remote_access_enabled() -> bool:
    env_val = os.getenv("AUTOCLIP_REMOTE_ACCESS", "").strip()
    if env_val:
        return env_val.lower() in _TRUTHY_VALUES
    return bool(load_remote_config().get("enabled", False))


def get_remote_token() -> str:
    env_token = os.getenv("AUTOCLIP_REMOTE_TOKEN", "").strip()
    if env_token:
        return env_token
    return str(load_remote_config().get("token") or "").strip()


def get_remote_port(default: int = DEFAULT_REMOTE_PORT) -> int:
    env_port = os.getenv("AUTOCLIP_PORT", "").strip()
    if env_port:
        return _normalize_port(env_port, default)
    return _normalize_port(load_remote_config().get("port"), default)


def get_config_allowed_hosts() -> tuple[str, ...]:
    cfg = load_remote_config()
    hosts: list[str] = []
    for item in cfg.get("allowed_hosts", "").split(","):
        cleaned = item.strip().lower()
        if cleaned:
            hosts.append(cleaned)
    public_url = cfg.get("public_url", "").strip()
    if public_url:
        parsed = urlsplit(public_url if "://" in public_url else f"https://{public_url}")
        if parsed.hostname:
            hosts.append(parsed.hostname.lower())
    return tuple(dict.fromkeys(hosts))


def _mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 8:
        return "****"
    return f"{token[:4]}...{token[-4:]}"


def _generate_qr_data_uri(data: str) -> str:
    if not data:
        return ""
    import qrcode

    img = qrcode.make(data)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def build_remote_config_payload(*, restart_required: bool = False) -> dict[str, Any]:
    cfg = load_remote_config()
    enabled = is_remote_access_enabled()
    port = get_remote_port()
    public_url = cfg["public_url"]
    token = get_remote_token()
    pairing_url = f"{public_url.rstrip('/')}/?token={token}" if (enabled and public_url and token) else ""
    qr_image = _generate_qr_data_uri(pairing_url) if pairing_url else ""
    return {
        "enabled": enabled,
        "port": port,
        "allowed_hosts": cfg["allowed_hosts"],
        "public_url": public_url,
        "has_token": bool(token),
        "token_masked": _mask_token(token),
        "pairing_url": pairing_url,
        "qr_image": qr_image,
        "restart_required": restart_required,
    }


def _extract_bearer_token(scope: Scope) -> str:
    auth_header = _header(scope, b"authorization").strip()
    if not auth_header:
        return ""
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _extract_cookie_token(scope: Scope) -> str:
    cookie_header = _header(scope, b"cookie")
    if not cookie_header:
        return ""
    cookie: SimpleCookie[str] = SimpleCookie()
    try:
        cookie.load(cookie_header)
    except Exception:  # noqa: BLE001
        return ""
    morsel = cookie.get(REMOTE_TOKEN_COOKIE)
    return morsel.value.strip() if morsel is not None else ""


class RemoteAuthMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        env_token = os.getenv("AUTOCLIP_REMOTE_TOKEN", "").strip()
        if not env_token and not is_remote_access_enabled():
            await self.app(scope, receive, send)
            return

        expected_token = get_remote_token()
        if not expected_token:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not path.startswith("/api/") or path in _PUBLIC_API_PATHS:
            await self.app(scope, receive, send)
            return

        host = _header(scope, b"host")
        forwarded_for = _header(scope, b"x-forwarded-for").strip()
        cf_connecting_ip = _header(scope, b"cf-connecting-ip").strip()
        if (
            is_loopback_client(scope)
            and host
            and _hostname(host) in LOCAL_HOSTNAMES
            and not forwarded_for
            and not cf_connecting_ip
        ):
            await self.app(scope, receive, send)
            return

        bearer_token = _extract_bearer_token(scope)
        cookie_token = _extract_cookie_token(scope)
        authorized = (
            (bool(bearer_token) and hmac.compare_digest(bearer_token, expected_token))
            or (bool(cookie_token) and hmac.compare_digest(cookie_token, expected_token))
        )
        if authorized:
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        response = JSONResponse(
            status_code=401,
            content={"detail": "Remote authentication required"},
        )
        await response(scope, receive, send)
