"""Unit tests for transport-agnostic Remote Access (host guard + token/cookie auth)."""
from __future__ import annotations

import hmac
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend.core.local_origin_guard import LocalOriginGuard, allowed_origins, is_host_allowed
from backend.core.remote_auth import (
    REMOTE_TOKEN_COOKIE,
    RemoteAuthMiddleware,
    build_remote_config_payload,
    get_remote_port,
    get_remote_token,
    is_remote_access_enabled,
    load_remote_config,
    save_remote_config,
)


@pytest.fixture(autouse=True)
def _isolated_remote_config(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "backend.core.remote_auth.get_remote_config_path",
        lambda: tmp_path / "remote_access.json",
    )
    monkeypatch.delenv("AUTOCLIP_REMOTE_ACCESS", raising=False)
    monkeypatch.delenv("AUTOCLIP_REMOTE_TOKEN", raising=False)
    monkeypatch.delenv("AUTOCLIP_PORT", raising=False)
    monkeypatch.delenv("AUTOCLIP_ALLOWED_HOSTS", raising=False)


class _PairPayload(BaseModel):
    token: str


class _RemoteConfigUpdate(BaseModel):
    enabled: bool | None = None
    port: int | None = None
    allowed_hosts: str | None = None
    public_url: str | None = None
    rotate_token: bool = False


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.state.remote_access_boot_enabled = is_remote_access_enabled()
    app.state.remote_access_boot_port = get_remote_port()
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

    @app.get("/api/v1/remote-access/config")
    async def get_remote_access_config():
        restart_required = (
            is_remote_access_enabled() != app.state.remote_access_boot_enabled
            or get_remote_port() != app.state.remote_access_boot_port
        )
        return build_remote_config_payload(restart_required=restart_required)

    @app.put("/api/v1/remote-access/config")
    async def update_remote_access_config(payload: _RemoteConfigUpdate):
        save_remote_config(
            enabled=payload.enabled,
            port=payload.port,
            allowed_hosts=payload.allowed_hosts,
            public_url=payload.public_url,
            rotate_token=payload.rotate_token,
        )
        restart_required = (
            is_remote_access_enabled() != app.state.remote_access_boot_enabled
            or get_remote_port() != app.state.remote_access_boot_port
        )
        return build_remote_config_payload(restart_required=restart_required)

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


def test_remote_access_config_api_persistence_qr_and_rotation(tmp_path):
    client = TestClient(_build_test_app())

    # Initial state: disabled, no token, no pairing_url/qr_image
    resp_get = client.get("/api/v1/remote-access/config", headers={"Host": "127.0.0.1:8000"})
    assert resp_get.status_code == 200
    data = resp_get.json()
    assert data["enabled"] is False
    assert data["port"] == 8000
    assert data["has_token"] is False
    assert data["pairing_url"] == ""
    assert data["qr_image"] == ""
    assert data["restart_required"] is False

    # Enable with public_url and custom port -> auto-generates token + QR code
    resp_put = client.put(
        "/api/v1/remote-access/config",
        json={
            "enabled": True,
            "port": 8123,
            "public_url": "https://autoclip.bmolab.web.id/",
            "allowed_hosts": "*.trycloudflare.com",
        },
        headers={"Host": "127.0.0.1:8000"},
    )
    assert resp_put.status_code == 200
    updated = resp_put.json()
    assert updated["enabled"] is True
    assert updated["port"] == 8123
    assert updated["has_token"] is True
    assert updated["token_masked"] != ""
    assert updated["restart_required"] is True
    first_token = load_remote_config()["token"]
    assert len(first_token) >= 24
    assert updated["pairing_url"] == f"https://autoclip.bmolab.web.id/?token={first_token}"
    assert updated["qr_image"].startswith("data:image/png;base64,")
    assert (tmp_path / "remote_access.json").is_file()

    # Rotate token -> generates a new distinct token
    resp_rotate = client.put(
        "/api/v1/remote-access/config",
        json={"rotate_token": True},
        headers={"Host": "127.0.0.1:8000"},
    )
    assert resp_rotate.status_code == 200
    rotated = resp_rotate.json()
    second_token = load_remote_config()["token"]
    assert second_token != first_token
    assert rotated["pairing_url"] == f"https://autoclip.bmolab.web.id/?token={second_token}"

    # Remote caller cannot access /api/v1/remote-access/config without token
    resp_remote_unauth = client.get(
        "/api/v1/remote-access/config",
        headers={"Host": "autoclip.bmolab.web.id"},
    )
    assert resp_remote_unauth.status_code == 401

    # Remote caller with valid Bearer token can access it
    resp_remote_auth = client.get(
        "/api/v1/remote-access/config",
        headers={
            "Host": "autoclip.bmolab.web.id",
            "Authorization": f"Bearer {second_token}",
        },
    )
    assert resp_remote_auth.status_code == 200


def test_remote_config_merges_with_local_origin_guard_and_env_overrides(monkeypatch):
    save_remote_config(
        enabled=True,
        port=8444,
        public_url="https://autoclip.bmolab.web.id",
        allowed_hosts="*.ts.net",
    )
    # Hostname from public_url and allowed_hosts from remote_access.json are both allowed
    assert is_host_allowed("autoclip.bmolab.web.id") is True
    assert is_host_allowed("my-box.tailnet.ts.net") is True
    assert is_host_allowed("evil.example.com") is False
    assert is_remote_access_enabled() is True
    assert get_remote_port() == 8444

    # Env vars override file config
    monkeypatch.setenv("AUTOCLIP_REMOTE_ACCESS", "0")
    monkeypatch.setenv("AUTOCLIP_PORT", "9001")
    monkeypatch.setenv("AUTOCLIP_REMOTE_TOKEN", "env-override-token")
    assert is_remote_access_enabled() is False
    assert get_remote_port() == 9001
    assert get_remote_token() == "env-override-token"


def test_local_origin_guard_allows_remote_origin_and_blocks_arbitrary_localhost_port(monkeypatch):
    monkeypatch.setenv("AUTOCLIP_REMOTE_TOKEN", "secret-token-123")
    monkeypatch.setenv("AUTOCLIP_ALLOWED_HOSTS", "autoclip.bmolab.web.id")

    client = TestClient(_build_test_app())

    # Reverse proxy rewrites Host to 127.0.0.1:8000 without X-Forwarded-Host,
    # while Origin is the configured remote host -> POST is allowed.
    resp_remote = client.post(
        "/api/v1/auth/pair",
        json={"token": "secret-token-123"},
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "https://autoclip.bmolab.web.id",
        },
    )
    assert resp_remote.status_code == 200

    # Untrusted local dev server on another port must still be rejected.
    resp_evil_local = client.post(
        "/api/v1/auth/pair",
        json={"token": "secret-token-123"},
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://localhost:9999",
        },
    )
    assert resp_evil_local.status_code == 403
    assert resp_evil_local.json()["error_code"] == "origin_not_allowed"
