from __future__ import annotations

import hashlib
import hmac
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from agent_coder import web as web_module
from agent_coder.web_auth import issue_session


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(web_module, "_web_secret", lambda: "secret")
    monkeypatch.setattr(web_module, "_bot_token", lambda: "bot-token")
    monkeypatch.setattr(web_module, "_telegram_allowed_ids", lambda: {123})
    monkeypatch.setattr(
        web_module.os,
        "getenv",
        lambda name, default="": (
            "my_test_bot" if name == "WEB_TELEGRAM_BOT_USERNAME" else default
        ),
    )
    app = web_module.create_app()
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    yield test_client
    await test_client.close()


def _telegram_payload() -> dict[str, str]:
    payload = {"id": "123", "first_name": "Test", "auth_date": str(int(time.time()))}
    check = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
    secret = hashlib.sha256(b"bot-token").digest()
    payload["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return payload


@pytest.mark.asyncio
async def test_api_requires_auth_and_login_sets_cookie(client: TestClient) -> None:
    unauthorized = await client.get("/api/projects")
    assert unauthorized.status == 401
    config_response = await client.get("/api/public-config")
    assert await config_response.json() == {"telegram_bot_username": "my_test_bot"}
    response = await client.post("/api/auth/telegram", json=_telegram_payload())
    assert response.status == 200
    assert "agent_coder_session" in response.cookies
    assert (await response.json())["csrf"]


@pytest.mark.asyncio
async def test_mutations_require_csrf(client: TestClient) -> None:
    token = issue_session("secret", 123)
    client.session.cookie_jar.update_cookies({"agent_coder_session": token})
    response = await client.post("/api/logout", json={})
    assert response.status == 403


@pytest.mark.asyncio
async def test_health_and_pwa_assets(client: TestClient) -> None:
    health = await client.get("/api/health")
    assert await health.json() == {"ok": True}
    index = await client.get("/")
    assert index.status == 200
    assert "Content-Security-Policy" in index.headers
    icon = await client.get("/icons/icon.svg")
    assert icon.status == 200
