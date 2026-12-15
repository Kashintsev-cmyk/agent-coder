from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder.codex.errors import NotFound
from agent_coder.telegram import codex_menu
from agent_coder.telegram import control_menu as menu
from agent_coder.telegram import executor_state as state
from agent_coder.telegram import state as tg_state
from agent_coder.telegram.handlers import shared

CHAT = 42


def callbacks(markup):
    return {b.callback_data for row in markup.inline_keyboard for b in row}


@pytest.fixture
def env(monkeypatch, tmp_path):
    a, b, denied = [tmp_path / name for name in ("alpha", "beta", "denied")]
    for p in (a, b, denied):
        p.mkdir()
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "executor.json")
    monkeypatch.setattr(tg_state, "STATE_PATH", tmp_path / "agent.json")
    monkeypatch.setattr(menu.rt.config, "TELEGRAM_USER_ID", CHAT)
    monkeypatch.setattr(menu.rt.config, "TELEGRAM_PROJECTS_DIRS", [tmp_path])
    monkeypatch.setattr(menu, "_list_projects", lambda: [a, b, denied])
    monkeypatch.setattr(menu.rt, "available", lambda: True)
    monkeypatch.setattr(menu.rt, "busy", lambda chat: False)
    monkeypatch.setattr(menu.rt, "_active", {})
    monkeypatch.setattr(menu, "_running", {})
    sessions = {}

    async def get(owner, sid):
        if sid not in sessions:
            raise NotFound("Missing")
        return sessions[sid]

    async def create(owner, path):
        sid = f"codex-{len(sessions)}"
        session = SimpleNamespace(
            id=sid,
            workspace=path,
            status=SimpleNamespace(value="ready"),
            last_task_id=None,
            revision=1,
        )
        sessions[sid] = session
        return session

    mgr = SimpleNamespace(
        workspaces=[a, b],
        get_session=AsyncMock(side_effect=get),
        list_sessions=AsyncMock(side_effect=lambda owner: list(sessions.values())),
        create_session=AsyncMock(side_effect=create),
        writing=Mock(return_value=False),
        writable={a},
        profiles={"default": tmp_path},
        read_limits=AsyncMock(return_value={}),
    )
    monkeypatch.setattr(menu.rt, "manager", lambda: mgr)
    return a, b, denied, mgr


@pytest.mark.asyncio
async def test_same_main_and_project_selection_does_not_create_session(env):
    a, b, denied, mgr = env
    _, home_agent = await menu.screen(CHAT, "home")
    _, projects = await menu.screen(CHAT, "projects")
    assert "ui:project:" + str(denied) in callbacks(projects)
    await menu.screen(CHAT, f"project:{a}")
    assert state.get_project(CHAT) == a
    assert tg_state.get_active_session(CHAT) is None
    assert state.get_codex_session(CHAT) is None
    mgr.create_session.assert_not_awaited()
    text, home_codex = await menu.screen(CHAT, "codex")
    assert "alpha" in text and "OpenAI Codex" in text
    assert callbacks(home_agent) == callbacks(home_codex)
    _, projects = await menu.screen(CHAT, "projects")
    assert "ui:project:" + str(b) in callbacks(projects)
    assert "ui:project:" + str(denied) not in callbacks(projects)
    with pytest.raises(ValueError):
        await menu.screen(CHAT, f"project:{denied}")
    assert state.get_project(CHAT) == a
    assert tg_state.get_active_session(CHAT) is None


@pytest.mark.asyncio
async def test_codex_and_agent_sessions_stay_independent_and_project_bound(env):
    a, b, _, mgr = env
    await menu.screen(CHAT, f"project:{a}")
    await menu.screen(CHAT, "new_session")
    agent_id = tg_state.get_active_session(CHAT)
    assert agent_id
    await menu.screen(CHAT, "codex")
    await menu.screen(CHAT, "new_session")
    codex_id = state.get_codex_session(CHAT)
    mgr.create_session.assert_awaited_once_with(menu.rt.owner(CHAT), a)
    assert codex_id and agent_id != codex_id
    await menu.screen(CHAT, f"project:{b}")
    text, _ = await menu.screen(CHAT, "home")
    assert "beta" in text and codex_id not in text
    assert await codex_menu.active_session(CHAT) is None
    with pytest.raises(ValueError):
        await menu.screen(CHAT, "open_codex:" + codex_id)
    await menu.screen(CHAT, "agent")
    assert shared._get_active_session(CHAT) is None
    await menu.screen(CHAT, f"project:{a}")
    assert shared._get_active_session(CHAT).id == agent_id
    await menu.screen(CHAT, "codex")
    assert (await codex_menu.active_session(CHAT)).id == codex_id
    assert tg_state.get_active_session(CHAT) == agent_id


@pytest.mark.asyncio
async def test_codex_settings_and_executors_are_separate(env):
    a, _, _, mgr = env
    await menu.screen(CHAT, "codex")
    await menu.screen(CHAT, f"project:{a}")
    await menu.screen(CHAT, "new_session")
    sid = state.get_codex_session(CHAT)
    _, executors = await menu.screen(CHAT, "executors")
    assert callbacks(executors) == {"ui:agent", "ui:codex", "ui:home"}
    _, settings = await menu.screen(CHAT, "settings")
    assert {"ui:profiles", "ui:models", "ui:write:" + sid} <= callbacks(settings)
    mgr.writing.return_value = True
    text, _ = await menu.screen(CHAT, "home")
    assert "Workspace-write" in text
    mgr.read_limits.assert_not_awaited()  # no network calls just to navigate


@pytest.mark.asyncio
async def test_missing_session_unavailable_and_no_fallback(env, monkeypatch):
    a, _, _, _ = env
    await menu.screen(CHAT, "codex")
    state.set_project(CHAT, a)
    state.set_codex_session(CHAT, "missing")
    assert await codex_menu.active_session(CHAT) is None
    monkeypatch.setattr(menu.rt, "available", lambda: False)
    text, markup = await menu.screen(CHAT, "home")
    assert "Codex недоступен" in text
    assert "ui:executors" in callbacks(markup)
    assert state.get_executor(CHAT) == "codex"


@pytest.mark.asyncio
async def test_menu_edits_one_message_and_rejects_stale_callbacks(env):
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        bot=AsyncMock(),
    )
    text, keyboard = await menu.screen(CHAT, "home")
    await codex_menu.show(msg, text, keyboard)
    token = keyboard.inline_keyboard[0][0].callback_data
    assert not codex_menu.consume(CHAT, 8, token)
    assert codex_menu.consume(CHAT, 7, token) == "projects"
    await codex_menu.show(msg, *await menu.screen(CHAT, "projects"))
    assert not codex_menu.consume(CHAT, 7, token)
    msg.answer.assert_awaited_once()
    msg.bot.edit_message_text.assert_awaited_once()
    assert all(len(k.encode()) <= 64 for k in codex_menu.actions)


@pytest.mark.asyncio
async def test_project_selection_and_executor_switch_rejected_during_agent_task(
    env, monkeypatch
):
    a, _, _, _ = env
    monkeypatch.setattr(menu, "_running", {CHAT: SimpleNamespace(done=lambda: False)})
    with pytest.raises(ValueError):
        await menu.screen(CHAT, f"project:{a}")
    with pytest.raises(ValueError):
        await menu.screen(CHAT, "codex")
    assert state.get_project(CHAT) is None
    assert state.get_executor(CHAT) == "agent"


@pytest.mark.asyncio
async def test_stale_codex_pointer_does_not_submit_to_old_project(env, monkeypatch):
    from agent_coder.telegram.handlers import task

    a, b, _, mgr = env
    await menu.screen(CHAT, "codex")
    await menu.screen(CHAT, f"project:{a}")
    await menu.screen(CHAT, "new_session")
    sid = state.get_codex_session(CHAT)
    await menu.screen(CHAT, f"project:{b}")
    execute = AsyncMock()
    monkeypatch.setattr(task.codex_runtime, "execute", execute)
    bot = SimpleNamespace(send_message=AsyncMock())
    await task._run_codex(
        bot, CHAT, sid, "wrong workspace", "request", expected_workspace=b
    )
    execute.assert_not_awaited()
    bot.send_message.assert_awaited_once_with(
        CHAT, "Выбери сессию для текущего проекта в /sessions"
    )


@pytest.mark.asyncio
async def test_callback_selects_project_in_same_menu(env):
    from datetime import UTC, datetime

    from aiogram.types import Chat, Message

    from agent_coder.telegram.handlers import commands

    a, _, _, mgr = env
    await menu.screen(CHAT, "codex")
    text, markup = await menu.screen(CHAT, "projects")
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        bot=AsyncMock(),
    )
    await codex_menu.show(msg, text, markup)
    token = next(
        key for key, action in codex_menu.actions.items() if action == f"project:{a}"
    )
    real_message = Message(
        message_id=7, date=datetime.now(UTC), chat=Chat(id=CHAT, type="private")
    )
    query = SimpleNamespace(
        message=real_message,
        data=token,
        from_user=SimpleNamespace(id=CHAT),
        answer=AsyncMock(),
    )
    # Exercise the actual registered callback without Telegram network access.
    show = AsyncMock()
    from pytest import MonkeyPatch

    with MonkeyPatch.context() as mp:
        mp.setattr(commands.codex_menu, "show", show)
        await commands.cb_dashboard(query)
        assert state.get_project(CHAT) == a
        show.assert_awaited_once()
        assert "Сессии · Codex" in show.await_args.args[1]
        await commands.cb_dashboard(query)
        show.assert_awaited_once()
    mgr.create_session.assert_not_awaited()
