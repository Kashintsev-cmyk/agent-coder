from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder.codex.errors import NotFound
from agent_coder.codex.model_settings import Catalog, ModelSettings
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
            model_settings=None,
            next_model_settings=None,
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
        can_write=lambda p: p == a,
        session_available=lambda s, catalog: (
            s.workspace in catalog and s.workspace.is_dir()
        ),
        profiles={"default": tmp_path},
        read_limits=AsyncMock(return_value={}),
        effective_model_settings=AsyncMock(return_value=ModelSettings()),
        model_defaults=AsyncMock(return_value=ModelSettings()),
        read_models=AsyncMock(return_value=Catalog((), True)),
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
    assert callbacks(executors) == {
        "ui:agent",
        "ui:codex",
        "ui:ollama",
        "ui:gigachat",
        "ui:home",
    }
    _, settings = await menu.screen(CHAT, "settings")
    assert {
        "ui:profiles",
        "ui:models:profile",
        "ui:models:session",
        "ui:models:effort-session",
        "ui:models:next",
        "ui:write:" + sid,
    } <= callbacks(settings)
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


def panel_message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=CHAT, type="private"),
        text="",
        answer=AsyncMock(
            side_effect=[SimpleNamespace(message_id=i) for i in range(7, 20)]
        ),
        bot=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", ["agent", "codex"])
async def test_current_panel(env, executor):
    from agent_coder.telegram.handlers import commands

    state.set_executor(CHAT, executor)
    state.set_project(CHAT, env[0])
    await menu.screen(CHAT, "new_session")
    msg = panel_message()
    await commands.cmd_current(msg)
    text = msg.answer.await_args.args[0]
    sid = (
        state.get_codex_session(CHAT)
        if executor == "codex"
        else tg_state.get_active_session(CHAT)
    )
    assert "Текущая сессия" in text and sid in text and "alpha" in text
    assert ("ready" if executor == "codex" else "Запросов") in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "help",
        "projects",
        "sessions",
        "current",
        "stats",
        "server",
        "model",
        "history",
        "delete",
        "yolo",
    ],
)
async def test_commands_replace_panel(env, command):
    from agent_coder.telegram.handlers import commands, ops

    state.set_project(CHAT, env[0])
    await menu.screen(CHAT, "new_session")
    msg = panel_message()
    await commands.cmd_start(msg)
    await getattr(ops if command == "server" else commands, "cmd_" + command)(msg)
    assert state.pref(CHAT, "menu") == "8"
    msg.bot.edit_message_text.assert_not_awaited()
    msg.bot.delete_message.assert_awaited_once()
    assert all(
        key.startswith("ui:")
        for key in callbacks(msg.answer.await_args.kwargs["reply_markup"])
    )


@pytest.mark.asyncio
async def test_failed_action_preserves_navigation(env):
    msg = panel_message()
    state.set_project(CHAT, env[0])
    await codex_menu.show(msg, *await menu.screen(CHAT, "sessions"))
    tokens = dict(zip(codex_menu.actions.values(), codex_menu.actions, strict=True))
    assert codex_menu.consume(CHAT, 7, tokens["new_session"])
    assert not codex_menu.consume(CHAT, 7, tokens["new_session"])
    assert codex_menu.consume(CHAT, 7, tokens["home"]) == "home"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["history", "delete", "yolo", "reasoning", "mode", "cost", "fork"]
)
async def test_codex_does_not_use_agent_commands(env, command):
    from agent_coder.telegram.handlers import commands

    state.set_project(CHAT, env[0])
    await menu.screen(CHAT, "new_session")
    state.set_executor(CHAT, "codex")
    msg = panel_message()
    await getattr(commands, "cmd_" + command)(msg)
    assert "Agent Coder" in msg.answer.await_args.args[0]
    assert not msg.answer.await_args.kwargs.get("reply_markup")


def token_for(action):
    return next(key for key, value in codex_menu.actions.items() if value == action)


@pytest.fixture
def click(monkeypatch):
    from datetime import UTC, datetime

    from aiogram.types import CallbackQuery, Chat, Message, User

    from agent_coder.telegram.handlers import commands

    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)

    async def press(msg, token, mid=7):
        message = Message(
            message_id=mid, date=datetime.now(UTC), chat=Chat(id=CHAT, type="private")
        ).as_(msg.bot)
        query = CallbackQuery(
            id="click",
            chat_instance="test",
            from_user=User(id=CHAT, is_bot=False, first_name="test"),
            message=message,
            data=token,
        )
        await commands.cb_dashboard(query)
        return answer.await_args

    return press


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", ["agent", "codex"])
async def test_back_restores_list_page_and_selection(env, executor, click, monkeypatch):
    from agent_coder.telegram.handlers import commands

    monkeypatch.setattr(menu, "PAGE_SIZE", 1)
    state.set_executor(CHAT, executor)
    msg = panel_message()
    await commands.cmd_projects(msg)
    await click(msg, token_for("projects:1"))
    await click(msg, token_for(f"project:{env[1]}"))
    await click(msg, token_for("back"))
    assert "2/" in msg.bot.edit_message_text.await_args.args[0]
    assert state.get_project(CHAT) == env[1]
    await click(msg, token_for("home"))
    assert state.get_executor(CHAT) == executor
    assert len(codex_menu.actions) == 9
    msg.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_agent_settings_nested_back_and_stale_buttons(env, click):
    from agent_coder.telegram.handlers import commands

    state.set_project(CHAT, env[0])
    await menu.screen(CHAT, "new_session")
    msg = panel_message()
    await commands.cmd_current(msg)
    old = token_for("panel:tier_toggle")
    await click(msg, token_for("panel:menu_model"))
    assert "Выбор модели" in msg.bot.edit_message_text.await_args.args[0]
    await click(msg, token_for("back"))
    assert "Текущая сессия" in msg.bot.edit_message_text.await_args.args[0]
    for token in [old, "ui:home", "ui:settings"]:
        assert "устарело" in (await click(msg, token)).args[0]
    assert msg.bot.edit_message_text.await_count == 2


@pytest.mark.asyncio
async def test_mutation_then_telegram_failure_keeps_home_without_replay(env, click):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    from agent_coder.telegram.handlers import commands

    state.set_executor(CHAT, "codex")
    state.set_project(CHAT, env[0])
    msg = panel_message()
    await commands.cmd_sessions(msg)
    create = token_for("new_session")
    home = token_for("home")
    msg.bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(text="x"), message="render failed"
    )
    await click(msg, create)
    assert "устарело" in (await click(msg, create)).args[0]
    env[3].create_session.assert_awaited_once()
    msg.bot.edit_message_text.side_effect = None
    await click(msg, home)
    assert "codex-0" in msg.bot.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", ["agent", "codex"])
async def test_session_page_back(env, executor, click, monkeypatch):
    from agent_coder.telegram.handlers import commands

    monkeypatch.setattr(menu, "PAGE_SIZE", 1)
    state.set_executor(CHAT, executor)
    state.set_project(CHAT, env[0])
    for _ in range(2):
        await menu.screen(CHAT, "new_session")
    msg = panel_message()
    await commands.cmd_sessions(msg)
    await click(msg, token_for("sessions:1"))
    sid = next(
        action for action in codex_menu.actions.values() if action.startswith("open_")
    )
    await click(msg, token_for(sid))
    assert "Текущая сессия" in msg.bot.edit_message_text.await_args.args[0]
    await click(msg, token_for("back"))
    text = msg.bot.edit_message_text.await_args.args[0]
    assert "2/2" in text and "alpha" in text
    assert state.get_executor(CHAT) == executor


@pytest.mark.asyncio
async def test_failed_edit_retries_read_only_and_rejects_changed_context(env, click):
    from agent_coder.telegram.handlers import commands

    msg = panel_message()
    await commands.cmd_start(msg)
    key = token_for("projects")
    msg.bot.edit_message_text.side_effect = RuntimeError("render")
    await click(msg, key)
    msg.bot.edit_message_text.side_effect = None
    await click(msg, key)
    project = token_for(f"project:{env[0]}")
    state.set_executor(CHAT, "codex")
    assert "устарело" in (await click(msg, project)).args[0]
    assert state.get_project(CHAT) is None
    await click(msg, token_for("home"))
    assert "OpenAI Codex" in msg.bot.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["clone", "ghnew", "balance", "read", "grep", "diff", "status", "log"]
)
async def test_codex_rejects_agent_only_tools(env, command):
    from agent_coder.telegram.handlers import commands, github, inspect

    state.set_executor(CHAT, "codex")
    msg = panel_message()
    module = (
        github
        if command in {"clone", "ghnew"}
        else commands
        if command == "balance"
        else inspect
    )
    args = (msg, None) if command in {"read", "grep", "diff", "log"} else (msg,)
    await getattr(module, "cmd_" + command)(*args)
    assert "Agent Coder" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_codex_submenus_and_home(env, click):
    from agent_coder.telegram.handlers import commands

    state.set_executor(CHAT, "codex")
    msg = panel_message()
    await commands.cmd_start(msg)
    await click(msg, token_for("settings"))
    await click(msg, token_for("models:profile"))
    await click(msg, token_for("back"))
    assert "profiles" in codex_menu.actions.values()
    await click(msg, token_for("home"))
    await commands.cmd_model(msg)
    assert state.pref(CHAT, "menu") == "8"
    assert state.get_executor(CHAT) == "codex"
    assert not state.pref(CHAT, "model:default")


@pytest.mark.asyncio
async def test_manual_providers_keep_separate_sessions(env):
    a, _, _, _ = env
    await menu.screen(CHAT, f"project:{a}")
    await menu.screen(CHAT, "new_session")
    old = tg_state.get_active_session(CHAT)
    for provider, model in (
        ("ollama", "ollama/qwen3.5:9b"),
        ("gigachat", "gigachat/GigaChat"),
    ):
        await menu.screen(CHAT, provider)
        assert tg_state.get_active_session(CHAT) is None
        await menu.screen(CHAT, "new_session")
        session = menu.agent_session(CHAT)
        assert session.model == model and session.model_manual
        with pytest.raises(ValueError):
            await menu.screen(CHAT, "open_agent:" + old)
    await menu.screen(CHAT, "agent")
    assert tg_state.get_active_session(CHAT) == old
