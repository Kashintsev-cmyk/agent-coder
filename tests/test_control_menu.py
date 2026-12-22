from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder.config import config
from agent_coder.telegram import control_menu as menu
from agent_coder.telegram import executor_state as state
from agent_coder.telegram import panels
from agent_coder.telegram import state as tg_state

CHAT = 42


def callbacks(markup):
    return {b.callback_data for row in markup.inline_keyboard for b in row}


@pytest.fixture
def env(monkeypatch, tmp_path):
    a, b, denied = [tmp_path / name for name in ("alpha", "beta", "denied")]
    for p in (a, b, denied):
        p.mkdir()
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "executor.json")
    monkeypatch.setattr(tg_state, "STATE_PATH", tmp_path / "agent.json")
    monkeypatch.setattr(config, "TELEGRAM_USER_ID", CHAT)
    monkeypatch.setattr(config, "TELEGRAM_PROJECTS_DIRS", [tmp_path])
    monkeypatch.setattr(menu, "_list_projects", lambda: [a, b, denied])
    monkeypatch.setattr(menu, "_running", {})
    return a, b, denied


@pytest.mark.asyncio
async def test_menu_edits_one_message_and_rejects_stale_callbacks(env):
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        bot=AsyncMock(),
    )
    text, keyboard = await menu.screen(CHAT, "home")
    await panels.show(msg, text, keyboard)
    token = keyboard.inline_keyboard[0][0].callback_data
    assert not panels.consume(CHAT, 8, token)
    assert panels.consume(CHAT, 7, token) == "projects"
    await panels.show(msg, *await menu.screen(CHAT, "projects"))
    assert not panels.consume(CHAT, 7, token)
    msg.answer.assert_awaited_once()
    msg.bot.edit_message_text.assert_awaited_once()
    assert all(len(k.encode()) <= 64 for k in panels.actions)


@pytest.mark.asyncio
async def test_project_selection_and_executor_switch_rejected_during_agent_task(
    env, monkeypatch
):
    a, _, _ = env
    monkeypatch.setattr(menu, "_running", {CHAT: SimpleNamespace(done=lambda: False)})
    with pytest.raises(ValueError):
        await menu.screen(CHAT, f"project:{a}")
    with pytest.raises(ValueError):
        await menu.screen(CHAT, "codex")
    assert state.get_project(CHAT) is None
    assert state.get_executor(CHAT) == "agent"


@pytest.mark.asyncio
async def test_callback_selects_project_in_same_menu(env):
    from datetime import UTC, datetime

    from aiogram.types import Chat, Message

    from agent_coder.telegram.handlers import commands

    a, _, _ = env
    await menu.screen(CHAT, "codex")
    text, markup = await menu.screen(CHAT, "projects")
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        bot=AsyncMock(),
    )
    await panels.show(msg, text, markup)
    token = next(
        key for key, action in panels.actions.items() if action == f"project:{a}"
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
        mp.setattr(commands.panels, "show", show)
        await commands.cb_dashboard(query)
        assert state.get_project(CHAT) == a
        show.assert_awaited_once()
        assert "Сессии · Codex" in show.await_args.args[1]
        await commands.cb_dashboard(query)
        show.assert_awaited_once()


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
@pytest.mark.parametrize("executor", ["agent"])
async def test_current_panel(env, executor):
    from agent_coder.telegram.handlers import commands

    state.set_executor(CHAT, executor)
    state.set_project(CHAT, env[0])
    await menu.screen(CHAT, "new_session")
    msg = panel_message()
    await commands.cmd_current(msg)
    text = msg.answer.await_args.args[0]
    sid = tg_state.get_active_session(CHAT)
    assert "Текущая сессия" in text and sid in text and "alpha" in text
    assert "Запросов" in text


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
    await panels.show(msg, *await menu.screen(CHAT, "sessions"))
    tokens = dict(zip(panels.actions.values(), panels.actions, strict=True))
    assert panels.consume(CHAT, 7, tokens["new_session"])
    assert not panels.consume(CHAT, 7, tokens["new_session"])
    assert panels.consume(CHAT, 7, tokens["home"]) == "home"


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
    return next(key for key, value in panels.actions.items() if value == action)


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
@pytest.mark.parametrize("executor", ["agent"])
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
    assert len(panels.actions) == 8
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
@pytest.mark.parametrize("executor", ["agent"])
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
        action for action in panels.actions.values() if action.startswith("open_")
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
async def test_manual_providers_keep_separate_sessions(env):
    a, _, _ = env
    await menu.screen(CHAT, f"project:{a}")
    await menu.screen(CHAT, "new_session")
    old = tg_state.get_active_session(CHAT)
    for provider, model in (("gigachat", "gigachat/GigaChat"),):
        await menu.screen(CHAT, provider)
        assert tg_state.get_active_session(CHAT) is None
        await menu.screen(CHAT, "new_session")
        session = menu.agent_session(CHAT)
        assert session.model == model and session.model_manual
        with pytest.raises(ValueError):
            await menu.screen(CHAT, "open_agent:" + old)
    await menu.screen(CHAT, "agent")
    assert tg_state.get_active_session(CHAT) == old


@pytest.fixture
def giga(env, monkeypatch):
    monkeypatch.setenv("GIGACHAT_MODELS", "GigaChat,GigaChat-Pro")
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "fake-key")
    monkeypatch.setenv("GIGACHAT_INPUT_PRICE", "0")
    monkeypatch.setenv("GIGACHAT_OUTPUT_PRICE", "0")
    state.set_executor(CHAT, "gigachat")
    return env


def actions(markup):
    return {data.removeprefix("ui:") for data in callbacks(markup)}


@pytest.mark.asyncio
async def test_gigachat_home_matches_core_menu(giga):
    text, markup = await menu.screen(CHAT, "home")
    assert actions(markup) == {
        "giga_model",
        "new_session",
        "sessions",
        "projects",
        "executors",
        "home",
    }
    assert "GigaChat" in text and "Ожидание задачи" in text
    assert "Усилие" not in text and "Выбери проект" in text
    text, _ = await menu.screen(CHAT, "new_session")
    assert "Выбери проект" in text


@pytest.mark.asyncio
async def test_gigachat_model_chosen_without_session(giga):
    text, _ = await menu.screen(CHAT, "giga_model_set:gigachat/GigaChat-Pro")
    assert "GigaChat-Pro" in text and menu.agent_session(CHAT) is None
    state.set_project(CHAT, giga[0])
    await menu.screen(CHAT, "new_session")
    assert menu.agent_session(CHAT).model == "gigachat/GigaChat-Pro"
    await menu.screen(CHAT, "giga_model_set:gigachat/GigaChat")
    assert menu.agent_session(CHAT).model == "gigachat/GigaChat"
    with pytest.raises(ValueError):
        await menu.screen(CHAT, "giga_model_set:gigachat/unknown")


@pytest.mark.asyncio
async def test_gigachat_session_panel_has_no_unsupported_settings(giga):
    state.set_project(CHAT, giga[0])
    await menu.screen(CHAT, "new_session")
    text, markup = await menu.screen(CHAT, "current")
    assert "GigaChat" in text and "Tier" not in text
    assert not {"tier_toggle", "menu_reasoning", "menu_verbosity"} & callbacks(markup)
    for name in ("stats", "settings"):
        text, _ = await menu.screen(CHAT, name)
        assert "GigaChat" in text and "Agent Coder" not in text


@pytest.mark.asyncio
async def test_gigachat_not_configured_is_reported(giga, monkeypatch):
    for name in ("CREDENTIALS", "AUTH_KEY", "API_KEY", "AUTHORIZATION_KEY"):
        monkeypatch.delenv("GIGACHAT_" + name, raising=False)
    monkeypatch.delenv("GIGACHAT_INPUT_PRICE")
    for action in ("home", "executors"):
        text, _ = await menu.screen(CHAT, action)
        assert "GIGACHAT_CREDENTIALS" in text and "GIGACHAT_INPUT_PRICE" in text
        assert "не настроен" in text.lower()
