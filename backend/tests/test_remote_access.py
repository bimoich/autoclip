"""Unit tests for transport-agnostic Remote Access (host guard + token/cookie auth)."""
from __future__ import annotations

import hmac
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend.core.local_origin_guard import LocalOriginGuard, allowed_origins, is_host_allowed
from backend.core.remote_auth import (
    REMOTE_TOKEN_COOKIE,
    RemoteAuthMiddleware,
    get_remote_token,
    is_remote_access_enabled,
)


class _PairPayload(BaseModel):
    token: str


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RemoteAuthMiddleware)
    app.add_middleware(LocalOriginGuard, origins=allowed_origins(), enforce_local_host=True)

    @app.get("/")
    async def root():
        return {"page": "spa"}

    @app.get("/api/v1/health")
    async def api_health():
        return {"status": "ok"}

    @app.get("/api/v1/projects")
    async def list_projects():
        return {"projects": []}

    @app.post("/api/v1/auth/pair")
    async def pair(payload: _PairPayload, request: Request):
        expected = get_remote_token()
        if not expected or not hmac.compare_digest(payload.token, expected):
            return JSONResponse(status_code=401, content={"detail": "Invalid token"})
        response = JSONResponse(content={"status": "ok"})
        response.set_cookie(
            key=REMOTE_TOKEN_COOKIE,
            value=expected,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    return app


def test_is_remote_access_enabled_truthy_values(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_REMOTE_ACCESS", raising=False)
    assert is_remote_access_enabled() is False

    for value in ("1", "true", "TRUE", "yes", "On"):
        monkeypatch.setenv("AUTOCLIP_REMOTE_ACCESS", value)
        assert is_remote_access_enabled() is True

    for value in ("0", "false", "no", ""):
        monkeypatch.setenv("AUTOCLIP_REMOTE_ACCESS", value)
        assert is_remote_access_enabled() is False


def test_allowed_hosts_exact_wildcard_and_rejected(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_ALLOWED_HOSTS", raising=False)
    assert is_host_allowed("127.0.0.1") is True
    assert is_host_allowed("localhost") is True
    assert is_host_allowed("autoclip.bmolab.web.id") is False

    monkeypatch.setenv(
        "AUTOCLIP_ALLOWED_HOSTS",
        "autoclip.bmolab.web.id, *.trycloudflare.com, *.ts.net",
    )
    assert is_host_allowed("autoclip.bmolab.web.id") is True
    assert is_host_allowed("abc-123.trycloudflare.com") is True
    assert is_host_allowed("my-pc.tailnet.ts.net") is True
    # Bare domain does not match leading wildcard
    assert is_host_allowed("trycloudflare.com") is False
    # Unrelated host is rejected
    assert is_host_allowed("evil.example.com") is False

    app = _build_test_app()
    client = TestClient(app)
    monkeypatch.delenv("AUTOCLIP_REMOTE_TOKEN", raising=False)

    assert client.get("/api/v1/health", headers={"Host": "autoclip.bmolab.web.id"}).status_code == 200
    assert client.get("/api/v1/health", headers={"Host": "demo.trycloudflare.com"}).status_code == 200
    resp_rejected = client.get("/api/v1/health", headers={"Host": "evil.example.com"})
    assert resp_rejected.status_code == 403
    assert resp_rejected.json()["error_code"] == "host_not_allowed"


def test_remote_auth_disabled_when_token_unset(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_REMOTE_TOKEN", raising=False)
    monkeypatch.setenv("AUTOCLIP_ALLOWED_HOSTS", "autoclip.bmolab.web.id")

    client = TestClient(_build_test_app())
    resp = client.get("/api/v1/projects", headers={"Host": "autoclip.bmolab.web.id"})
    assert resp.status_code == 200


def test_remote_auth_localhost_bypass_and_proxy_enforcement(monkeypatch):
    monkeypatch.setenv("AUTOCLIP_REMOTE_TOKEN", "secret-token-123")
    monkeypatch.setenv("AUTOCLIP_ALLOWED_HOSTS", "*.trycloudflare.com")

    client = TestClient(_build_test_app())

    # Direct localhost bypasses auth
    resp_local = client.get("/api/v1/projects", headers={"Host": "127.0.0.1:8000"})
    assert resp_local.status_code == 200

    # Proxied request with X-Forwarded-For or CF-Connecting-IP cannot bypass auth
    resp_xff = client.get(
        "/api/v1/projects",
        headers={"Host": "127.0.0.1:8000", "X-Forwarded-For": "203.0.113.10"},
    )
    assert resp_xff.status_code == 401

    resp_cf = client.get(
        "/api/v1/projects",
        headers={"Host": "127.0.0.1:8000", "CF-Connecting-IP": "203.0.113.10"},
    )
    assert resp_cf.status_code == 401

    # Remote host without token -> 401 on /api/*, 200 on non-/api/ and /api/v1/health
    assert client.get("/", headers={"Host": "demo.trycloudflare.com"}).status_code == 200
    assert client.get("/api/v1/health", headers={"Host": "demo.trycloudflare.com"}).status_code == 200
    assert client.get("/api/v1/projects", headers={"Host": "demo.trycloudflare.com"}).status_code == 401


def test_remote_auth_bearer_and_pair_cookie(monkeypatch):
    monkeypatch.setenv("AUTOCLIP_REMOTE_TOKEN", "secret-token-123")
    monkeypatch.setenv("AUTOCLIP_ALLOWED_HOSTS", "autoclip.bmolab.web.id")

    client = TestClient(_build_test_app())

    # Bearer token -> 200
    resp_bearer = client.get(
        "/api/v1/projects",
        headers={
            "Host": "autoclip.bmolab.web.id",
            "Authorization": "Bearer secret-token-123",
        },
    )
    assert resp_bearer.status_code == 200

    # Wrong bearer token -> 401
    resp_bad_bearer = client.get(
        "/api/v1/projects",
        headers={
            "Host": "autoclip.bmolab.web.id",
            "Authorization": "Bearer wrong-token",
        },
    )
    assert resp_bad_bearer.status_code == 401

    # Pair with wrong token -> 401
    resp_bad_pair = client.post(
        "/api/v1/auth/pair",
        json={"token": "wrong-token"},
        headers={"Host": "autoclip.bmolab.web.id"},
    )
    assert resp_bad_pair.status_code == 401

    # Pair with valid token -> 200 + HttpOnly SameSite=lax cookie
    resp_pair = client.post(
        "/api/v1/auth/pair",
        json={"token": "secret-token-123"},
        headers={"Host": "autoclip.bmolab.web.id"},
    )
    assert resp_pair.status_code == 200
    set_cookie = resp_pair.headers.get("set-cookie", "")
    assert f"{REMOTE_TOKEN_COOKIE}=secret-token-123" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()

    # Subsequent request with cookie -> 200
    resp_cookie = client.get(
        "/api/v1/projects",
        headers={"Host": "autoclip.bmolab.web.id"},
    )
    assert resp_cookie.status_code == 200
