from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from agent_coder import web as web_module
from agent_coder.web_auth import csrf_token, issue_session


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


@pytest.mark.asyncio
async def test_legacy_turnkey_endpoint_is_removed(client: TestClient) -> None:
    response = await client.post(
        "/api/turnkey/old-task/drop",
        json={},
        headers=_authenticated_headers(client),
    )
    assert response.status == 404


def _authenticated_headers(client: TestClient) -> dict[str, str]:
    token = issue_session("secret", 123)
    client.session.cookie_jar.update_cookies({"agent_coder_session": token})
    return {"X-CSRF-Token": csrf_token("secret", token)}


@pytest.mark.asyncio
async def test_sessions_sorted_by_creation_across_executors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(web_module, "_list_projects", lambda: [workspace])
    monkeypatch.setattr(web_module.config, "TELEGRAM_USER_ID", 123)
    agent = web_module.Session.new(
        str(workspace), web_module.catalog.default().id, chat_id=123
    )
    agent.created_at = 20
    agent.updated_at = 40
    monkeypatch.setattr(web_module.Session, "list_all", lambda **kwargs: [agent])

    async def codex_sessions(request, op):
        assert op == "sessions"
        return [
            {"id": "cx:old", "created_at": 10},
            {"id": "cx:new", "created_at": 30},
        ]

    monkeypatch.setattr(web_module, "_cx_call", codex_sessions)
    response = await web_module.list_sessions({web_module.USER_ID: 123})
    assert response.status == 200
    assert [item["id"] for item in json.loads(response.text)] == [
        "cx:new",
        agent.id,
        "cx:old",
    ]


@pytest.mark.asyncio
async def test_fork_session_requires_owner_allowed_workspace_and_csrf(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(web_module, "_list_projects", lambda: [workspace])
    source = web_module.Session.new(
        str(workspace),
        web_module.catalog.default().id,
        chat_id=123,
    )
    source.work_state = {"todo": ["Запустить тесты"]}
    source.save()
    route = f"/api/sessions/{source.id}/fork"
    assert (await client.post(route)).status == 401
    headers = _authenticated_headers(client)
    assert (await client.post(route)).status == 403
    response = await client.post(route, headers=headers)
    assert response.status == 201
    child = web_module.Session.load((await response.json())["id"])
    assert child is not None and child.id != source.id
    assert child.workspace == source.workspace and child.chat_id == 123
    assert child.work_state["todo"] == ["Запустить тесты"]

    source.chat_id = 999
    source.save()
    assert (await client.post(route, headers=headers)).status == 404
    source.chat_id = 123
    source.workspace = str(tmp_path)
    source.save()
    assert (await client.post(route, headers=headers)).status == 404


@pytest.mark.asyncio
async def test_models_endpoint_returns_curated_capabilities(client: TestClient) -> None:
    assert (await client.get("/api/models")).status == 401
    _authenticated_headers(client)
    response = await client.get("/api/models")
    assert response.status == 200
    models = await response.json()
    assert models
    assert {"id", "name", "reasoning_levels", "web_search"} <= models[0].keys()


@pytest.mark.asyncio
async def test_start_task_rejects_unknown_model_without_mutation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved: list[bool] = []
    session = SimpleNamespace(
        id="test-session",
        model=web_module.catalog.default().id,
        model_manual=False,
        web_search=False,
        reasoning_effort="",
        reasoning_user_set=False,
        verbosity="",
        verbosity_user_set=False,
        save=lambda: saved.append(True),
    )

    def set_model(model_id: str, *, user_selected: bool = True) -> None:
        session.model = model_id
        if user_selected:
            session.model_manual = True

    def set_reasoning(level: str, *, user_selected: bool = True) -> None:
        session.reasoning_effort = level
        session.reasoning_user_set = user_selected

    session.set_model = set_model
    session.set_reasoning = set_reasoning
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)
    headers = _authenticated_headers(client)
    response = await client.post(
        "/api/sessions/test-session/tasks",
        json={"prompt": "test", "model": "unknown/not-a-model", "web_search": True},
        headers=headers,
    )
    assert response.status == 400
    assert session.model_manual is False
    assert session.web_search is False
    assert saved == []


@pytest.mark.asyncio
async def test_start_task_applies_valid_composer_settings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = next(
        item
        for item in web_module.catalog.all()
        if web_module.reasoning_levels_for(item.id, item.reasoning_effort)
    )
    effort = web_module.reasoning_levels_for(model.id, model.reasoning_effort)[0]
    saved: list[bool] = []
    session = SimpleNamespace(
        id="test-session",
        model=web_module.catalog.default().id,
        model_manual=False,
        web_search=False,
        reasoning_effort="",
        reasoning_user_set=False,
        verbosity="",
        verbosity_user_set=False,
        save=lambda: saved.append(True),
    )

    def set_model(model_id: str, *, user_selected: bool = True) -> None:
        session.model = model_id
        if user_selected:
            session.model_manual = True

    def set_reasoning(level: str, *, user_selected: bool = True) -> None:
        session.reasoning_effort = level
        session.reasoning_user_set = user_selected

    session.set_model = set_model
    session.set_reasoning = set_reasoning

    async def fake_run_task(*_args) -> None:
        return None

    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)
    monkeypatch.setattr(web_module, "_run_task", fake_run_task)
    response = await client.post(
        "/api/sessions/test-session/tasks",
        json={
            "prompt": "test",
            "model": model.id,
            "web_search": True,
            "reasoning_effort": effort,
        },
        headers=_authenticated_headers(client),
    )
    assert response.status == 202
    assert session.model == model.id
    assert session.model_manual is True
    assert session.web_search is True
    assert session.reasoning_effort == effort
    assert saved == [True]


def test_web_search_tool_can_be_excluded_from_web_registry() -> None:
    from agent_coder.tools import build_registry

    assert build_registry(include_web_search=True).get("web_search") is not None
    assert build_registry(include_web_search=False).get("web_search") is None


@pytest.mark.asyncio
async def test_session_rename_checks_auth_and_updates_title(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved: list[bool] = []
    session = SimpleNamespace(
        id="owned-session",
        title="Старое имя",
        rename=lambda value: setattr(session, "title", value),
        save=lambda: saved.append(True),
    )
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)

    unauthorized = await client.post(
        "/api/sessions/owned-session/rename", json={"name": "Новое имя"}
    )
    assert unauthorized.status == 401

    response = await client.post(
        "/api/sessions/owned-session/rename",
        json={"name": "  Новое имя  "},
        headers=_authenticated_headers(client),
    )
    assert response.status == 200
    assert await response.json() == {"id": "owned-session", "title": "Новое имя"}
    assert saved == [True]


@pytest.mark.asyncio
async def test_session_rename_rejects_empty_name(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = SimpleNamespace(
        id="owned-session",
        title="Старое имя",
        rename=lambda value: setattr(session, "title", value),
        save=lambda: pytest.fail("invalid rename must not save"),
    )
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)

    response = await client.post(
        "/api/sessions/owned-session/rename",
        json={"name": "   "},
        headers=_authenticated_headers(client),
    )
    assert response.status == 400
    assert session.title == "Старое имя"


@pytest.mark.asyncio
async def test_session_export_includes_only_user_and_assistant_messages(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = SimpleNamespace(
        id="owned-session",
        title="Экспорт",
        messages=[
            {"role": "user", "content": "Запрос"},
            {"role": "assistant", "content": "Ответ"},
            {"role": "tool", "content": "Секретный вывод инструмента"},
        ],
    )
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)

    response = await client.get(
        "/api/sessions/owned-session/export",
        headers=_authenticated_headers(client),
    )
    body = await response.text()
    assert response.status == 200
    assert response.content_type == "text/markdown"
    assert "# Экспорт" in body
    assert "Запрос" in body
    assert "Ответ" in body
    assert "Секретный вывод инструмента" not in body


@pytest.mark.asyncio
async def test_session_delete_rejects_last_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = SimpleNamespace(
        id="owned-session",
        workspace="/project",
        delete=lambda: pytest.fail("last session must not be deleted"),
    )
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)
    monkeypatch.setattr(
        web_module.Session,
        "list_all",
        classmethod(lambda cls, chat_id=None: [session]),
    )
    monkeypatch.setattr(web_module, "_projects", lambda: [{"path": "/project"}])

    response = await client.post(
        "/api/sessions/owned-session/delete",
        json={},
        headers=_authenticated_headers(client),
    )
    assert response.status == 409


@pytest.mark.asyncio
async def test_session_delete_rejects_active_task(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = SimpleNamespace(
        id="owned-session",
        workspace="/project",
        delete=lambda: pytest.fail("active session must not be deleted"),
    )
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)
    state = client.server.app[web_module.APP_STATE]
    state.tasks["active-task"] = web_module.WebTask(
        task_id="active-task", session_id="owned-session"
    )

    response = await client.post(
        "/api/sessions/owned-session/delete",
        json={},
        headers=_authenticated_headers(client),
    )
    assert response.status == 409


@pytest.mark.asyncio
async def test_session_delete_removes_owned_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted: list[bool] = []
    session = SimpleNamespace(
        id="owned-session",
        workspace="/project",
        delete=lambda: deleted.append(True) or 3,
    )
    other = SimpleNamespace(id="other-session", workspace="/project")
    monkeypatch.setattr(web_module, "_session_owned", lambda *_: session)
    monkeypatch.setattr(
        web_module.Session,
        "list_all",
        classmethod(lambda cls, chat_id=None: [session, other]),
    )
    monkeypatch.setattr(web_module, "_projects", lambda: [{"path": "/project"}])

    response = await client.post(
        "/api/sessions/owned-session/delete",
        json={},
        headers=_authenticated_headers(client),
    )
    assert response.status == 200
    assert await response.json() == {"ok": True, "removed": 3}
    assert deleted == [True]


async def test_create_project_profile(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(web_module, "bots_dir", lambda: tmp_path)
    monkeypatch.setattr(web_module.config, "TELEGRAM_PROJECTS_DIRS", [tmp_path])
    request = SimpleNamespace(
        content_length=0,
        json=AsyncMock(return_value={"name": "web-api", "profile": {"kind": "web"}}),
    )
    response = await web_module.create_project(request)
    assert response.status == 201
    assert "aiohttp" in (tmp_path / "web-api/pyproject.toml").read_text()
    assert (await web_module.create_project(request)).status == 409
    request.json.return_value = {"name": "../outside"}
    assert (await web_module.create_project(request)).status == 400
    monkeypatch.setattr(web_module.config, "TELEGRAM_PROJECTS_DIRS", [])
    assert (await web_module.create_project(request)).status == 403


@pytest.mark.asyncio
async def test_codex_routes_require_owner_and_csrf(client, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(web_module.config, "TELEGRAM_USER_ID", 123)
    rpc = AsyncMock(return_value={"write": True})
    monkeypatch.setattr(web_module, "call", rpc)
    path = "/api/codex/access"
    payload = {"session_id": "cx:test", "enabled": True}
    assert (await client.post(path, json=payload)).status == 401
    headers = _authenticated_headers(client)
    assert (await client.post(path, json=payload)).status == 403
    rpc.assert_not_awaited()
    response = await client.post(path, json=payload, headers=headers)
    assert response.status == 200
    assert rpc.await_args.args[1]["op"] == "write"
    assert rpc.await_args.args[1]["csrf"] == headers["X-CSRF-Token"]
    monkeypatch.setattr(web_module.config, "TELEGRAM_USER_ID", 999)
    assert (await client.post(path, json=payload, headers=headers)).status == 403
    assert rpc.await_count == 1


@pytest.mark.asyncio
async def test_manual_provider_session_creation(client, monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(
        web_module,
        "_project_for_path",
        lambda _: {"path": str(workspace), "name": "project"},
    )
    headers = _authenticated_headers(client)
    for executor, model in (
        ("ollama", "ollama/qwen3.5:9b"),
        ("gigachat", "gigachat/GigaChat"),
    ):
        response = await client.post(
            "/api/sessions",
            json={"project": str(workspace), "executor": executor},
            headers=headers,
        )
        assert response.status == 201
        data = await response.json()
        assert (
            data["executor"] == executor
            and data["model"] == model
            and data["model_manual"]
        )
        rejected = await client.post(
            f"/api/sessions/{data['id']}/tasks",
            json={
                "prompt": "test",
                "model": "ollama/qwen3:8b"
                if executor == "gigachat"
                else "gigachat/GigaChat",
            },
            headers=headers,
        )
        assert rejected.status == 400


@pytest.mark.asyncio
async def test_codex_settings_http_routes(client, monkeypatch):
    from unittest.mock import AsyncMock

    rpc = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(web_module, "_cx_call", rpc)

    models = "/api/codex/models"
    settings = "/api/codex/settings"

    assert (await client.get(models)).status == 401
    assert (await client.post(settings, json={})).status == 401

    headers = _authenticated_headers(client)

    assert (await client.post(settings, json={})).status == 403
    rpc.assert_not_awaited()

    response = await client.get(models)
    assert response.status == 200
    assert await response.json() == {"ok": True}
    assert rpc.await_args.args[1] == "models"

    payload = {
        "session_id": "cx:sid",
        "profile": "default",
        "action": "set",
        "model": "model-a",
        "effort": "low",
        "expected_revision": 7,
        "expected_settings": {
            "model": "model-a",
            "effort": "high",
        },
    }

    response = await client.post(settings, json=payload, headers=headers)
    assert response.status == 200
    assert await response.json() == {"ok": True}
    assert rpc.await_args.args[1] == "settings"
    assert rpc.await_args.kwargs == payload


@pytest.mark.asyncio
async def test_independent_owner_login(client, monkeypatch):
    key = "test-owner-access-key"
    expected = hashlib.sha256(key.encode()).hexdigest()
    original = web_module.os.getenv

    monkeypatch.setattr(
        web_module.os,
        "getenv",
        lambda name, default="": (
            expected if name == "WEB_ACCESS_KEY_HASH" else original(name, default)
        ),
    )
    monkeypatch.setattr(web_module.config, "TELEGRAM_USER_ID", 123)
    monkeypatch.setattr(web_module, "_bot_token", lambda: "")

    response = await client.post("/api/auth/key", json={"key": "wrong"})
    assert response.status == 403

    response = await client.post("/api/auth/key", json={"key": key})
    assert response.status == 200
    assert (await response.json())["csrf"]

    cookie = response.cookies["agent_coder_session"]
    assert cookie["secure"]
    assert cookie["httponly"]
    client.session.cookie_jar.update_cookies({"agent_coder_session": cookie.value})
    response = await client.get("/api/me")
    assert response.status == 200
    assert (await response.json())["user_id"] == 123


@pytest.mark.asyncio
async def test_owner_login_rate_limit(client, monkeypatch):
    expected = hashlib.sha256(b"test-key").hexdigest()
    monkeypatch.setattr(
        web_module.os,
        "getenv",
        lambda name, default="": expected if name == "WEB_ACCESS_KEY_HASH" else default,
    )
    monkeypatch.setattr(web_module.config, "TELEGRAM_USER_ID", 123)

    for _ in range(10):
        response = await client.post("/api/auth/key", json={"key": "wrong"})
        assert response.status == 403

    response = await client.post("/api/auth/key", json={"key": "test-key"})
    assert response.status == 429
    assert response.headers["Retry-After"] == "60"


@pytest.mark.asyncio
async def test_owner_login_disabled(client):
    response = await client.post("/api/auth/key", json={"key": "test"})
    assert response.status == 503


@pytest.mark.asyncio
async def test_pwa_install_icons(client):
    manifest = await client.get("/manifest.webmanifest")
    assert manifest.status == 200
    data = json.loads(await manifest.text())

    assert {icon["sizes"] for icon in data["icons"]} == {"192x192", "512x512"}

    for icon in data["icons"]:
        response = await client.get(icon["src"])
        assert response.status == 200
        assert response.content_type == "image/png"
        assert (await response.read()).startswith(b"\x89PNG")
