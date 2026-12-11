"""
Lightweight ASGI middleware for transport-agnostic Remote Access authentication.

Enabled ONLY when AUTOCLIP_REMOTE_TOKEN is non-empty:
- Non-/api/ paths (SPA assets, /, /manifest.json, /health) and /api/v1/auth/pair,
  /api/v1/health pass through so the SPA can boot and pair.
- Direct local requests (Host in LOCAL_HOSTNAMES with no X-Forwarded-For or
  CF-Connecting-IP header) bypass auth so local Tauri desktop stays frictionless.
- All other /api/* requests require either Authorization: Bearer <token> or
  cookie autoclip_remote_token matching AUTOCLIP_REMOTE_TOKEN via hmac.compare_digest.
"""
from __future__ import annotations

import hmac
import os
from http.cookies import SimpleCookie

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.core.local_origin_guard import LOCAL_HOSTNAMES, _header, _hostname

REMOTE_TOKEN_COOKIE = "autoclip_remote_token"
_TRUTHY_VALUES = {"1", "true", "yes", "on"}
_PUBLIC_API_PATHS = {"/api/v1/auth/pair", "/api/v1/health", "/api/health"}


def is_remote_access_enabled() -> bool:
    return os.getenv("AUTOCLIP_REMOTE_ACCESS", "").strip().lower() in _TRUTHY_VALUES


def get_remote_token() -> str:
    return os.getenv("AUTOCLIP_REMOTE_TOKEN", "").strip()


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
        if host and _hostname(host) in LOCAL_HOSTNAMES and not forwarded_for and not cf_connecting_ip:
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
            content={"detail": "Unauthorized", "error_code": "remote_auth_required"},
        )
        await response(scope, receive, send)
