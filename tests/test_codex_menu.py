from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder.codex.model_settings import ModelSettings
from agent_coder.telegram import codex_menu as menu
from agent_coder.telegram import control_menu


@pytest.mark.asyncio
async def test_window(monkeypatch, tmp_path):
    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    monkeypatch.setattr(menu.rt.config, "TELEGRAM_USER_ID", 1)
    monkeypatch.setattr(
        menu.rt, "manager", lambda: SimpleNamespace(workspaces=[tmp_path])
    )
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=1),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        bot=AsyncMock(),
    )
    text, kb = await control_menu.screen(1, "home")
    await menu.show(msg, text, kb)
    key = kb.inline_keyboard[0][0].callback_data
    assert not menu.consume(1, 8, key)
    assert menu.consume(1, 7, key) == "projects"
    assert not menu.consume(1, 7, key)
    await menu.show(msg, *await control_menu.screen(1, "home"))
    msg.bot.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_specific(monkeypatch):
    mgr = AsyncMock()
    monkeypatch.setattr(menu.rt.config, "TELEGRAM_USER_ID", 1)
    monkeypatch.setattr(menu.rt, "manager", lambda: mgr)
    monkeypatch.setattr(
        menu.rt, "_active", {(1, "a"): "x", (1, "b"): "y", (2, "c"): "z"}
    )
    assert not await menu.rt.cancel(1)
    assert not await menu.rt.cancel(1, "z")
    assert await menu.rt.cancel(1, "y")
    mgr.cancel.assert_awaited_once_with(menu.rt.owner(1), "y")


@pytest.mark.asyncio
async def test_busy_profile_and_write(monkeypatch, tmp_path):
    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    monkeypatch.setattr(menu.rt.config, "TELEGRAM_USER_ID", 1)
    mgr = AsyncMock()
    mgr.effective_model_settings.return_value = ModelSettings()
    mgr.model_defaults.return_value = ModelSettings()
    monkeypatch.setattr(menu.rt, "manager", lambda: mgr)
    monkeypatch.setattr(menu.rt, "busy", lambda c: True)
    menu.state.set_codex_session(1, "a")
    monkeypatch.setattr(menu, "active_session", AsyncMock(return_value=None))
    for action in ["profile:b", "write:a"]:
        with pytest.raises(ValueError):
            await menu.screen(1, action)
    mgr.select_profile.assert_not_called()
    mgr.set_write.assert_not_called()


@pytest.mark.asyncio
async def test_start_reopens_menu_and_retires_old_window(monkeypatch, tmp_path):
    from agent_coder.telegram.handlers import commands
    from agent_coder.telegram.keyboards import dashboard_keyboard

    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    monkeypatch.setattr(menu.rt.config, "TELEGRAM_USER_ID", 1)
    monkeypatch.setattr(
        control_menu,
        "screen",
        AsyncMock(side_effect=lambda *a: ("home", dashboard_keyboard())),
    )
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=1, type="private"),
        answer=AsyncMock(
            side_effect=[SimpleNamespace(message_id=7), SimpleNamespace(message_id=12)]
        ),
        bot=AsyncMock(),
    )
    await commands.cmd_start(msg)
    old_token = next(iter(menu.actions))
    await commands.cmd_start(msg)
    assert menu.state.pref(1, "menu") == "12"
    assert not menu.consume(1, 7, old_token)
    assert msg.answer.await_count == 2
    msg.bot.delete_message.assert_awaited_once_with(chat_id=1, message_id=7)
    msg.bot.edit_message_text.assert_not_awaited()

    await menu.show(msg, "other", dashboard_keyboard())
    msg.bot.edit_message_text.assert_awaited_once()
    assert msg.answer.await_count == 2


@pytest.mark.asyncio
async def test_reopen_falls_back_to_disabling_old_buttons(monkeypatch, tmp_path):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import DeleteMessage

    from agent_coder.telegram.keyboards import dashboard_keyboard

    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    menu.state.update(1, menu="7")
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=1),
        answer=AsyncMock(return_value=SimpleNamespace(message_id=12)),
        bot=AsyncMock(),
    )
    msg.bot.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=1, message_id=7),
        message="message can't be deleted",
    )
    await menu.show(msg, "home", dashboard_keyboard(), reopen=True)
    assert menu.state.pref(1, "menu") == "12"
    msg.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=1, message_id=7, reply_markup=None
    )


@pytest.mark.asyncio
async def test_reopen_send_failure_keeps_old_menu(monkeypatch, tmp_path):
    from agent_coder.telegram.keyboards import dashboard_keyboard

    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    menu.state.update(1, menu="7")
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=1),
        answer=AsyncMock(side_effect=RuntimeError("send failed")),
        bot=AsyncMock(),
    )
    with pytest.raises(RuntimeError, match="send failed"):
        await menu.show(msg, "home", dashboard_keyboard(), reopen=True)
    assert menu.state.pref(1, "menu") == "7"
    msg.bot.delete_message.assert_not_awaited()


@pytest.mark.parametrize(
    "scope, operation, value, revision",
    [
        ("profile", "choose", "model-a", None),
        ("profile", "auto", "", None),
        ("profile", "effort", "high", None),
        ("session", "choose", "model-a", 7),
        ("session", "auto", "", 7),
        ("session", "inherit", "", 7),
        ("session", "effort", "high", 7),
        ("session", "effort", "", 7),
        ("session", "once", "high", 7),
        ("session", "once", "", 7),
    ],
)
def test_model_snapshot_roundtrip(scope, operation, value, revision):
    base = ModelSettings("model-a", "low")
    action = menu.model_action_snapshot(
        f"model:{scope}:{operation}:{value}",
        base,
        revision,
    )

    assert menu.parse_model_action(action.removeprefix("model:")) == (
        scope,
        operation,
        value,
        revision,
        base,
    )

    assert not menu.retryable(action)


@pytest.mark.parametrize(
    "arg",
    [
        "session:effort:high",
        'session:effort:high|[null,"model-a","low"]',
        'session:effort:high|[-1,"model-a","low"]',
        'session:effort:high|[true,"model-a","low"]',
        'profile:effort:high|[7,"model-a","low"]',
        'unknown:effort:high|[null,"model-a","low"]',
        "session:effort:high|invalid",
    ],
)
def test_invalid_model_snapshot_rejected(arg):
    with pytest.raises(ValueError):
        menu.parse_model_action(arg)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route, scope, operations",
    [
        ("models:profile", "profile", {"auto", "choose"}),
        ("models:session", "session", {"auto", "inherit", "choose"}),
        ("models:effort-profile", "profile", {"effort"}),
        ("models:effort-session", "session", {"effort"}),
        ("models:next", "session", {"once"}),
    ],
)
async def test_model_buttons_include_snapshot(
    monkeypatch, tmp_path, route, scope, operations
):
    from agent_coder.codex.model_settings import Catalog, ModelChoice

    base = ModelSettings("model-a", "low")
    session = SimpleNamespace(
        id="sid",
        workspace=tmp_path,
        revision=7,
        model_settings=None,
        next_model_settings=None,
    )

    mgr = SimpleNamespace(
        effective_model_settings=AsyncMock(return_value=base),
        model_defaults=AsyncMock(return_value=base),
        writing=lambda sid: False,
        can_write=lambda workspace: False,
        read_models=AsyncMock(
            return_value=Catalog(
                (ModelChoice("model-a", ("low", "high"), "low", True),),
                True,
            )
        ),
    )

    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    monkeypatch.setattr(menu.rt, "manager", lambda: mgr)
    monkeypatch.setattr(menu.rt, "owner", lambda chat: chat)
    monkeypatch.setattr(menu, "active_session", AsyncMock(return_value=session))

    _, markup = await menu.screen(1, route)

    found = set()

    for row in markup.inline_keyboard:
        for button in row:
            action = button.callback_data or ""
            if not action.startswith("ui:model:"):
                continue

            parsed = menu.parse_model_action(action.removeprefix("ui:model:"))
            actual_scope, operation, _, revision, settings = parsed

            assert actual_scope == scope
            assert revision == (7 if scope == "session" else None)
            assert settings == base
            found.add(operation)

    assert found == operations


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope, operation, value, revision",
    [
        ("profile", "effort", "high", None),
        ("session", "effort", "high", 7),
        ("session", "once", "high", 7),
        ("session", "once", "", 7),
        ("session", "inherit", "", 7),
        ("session", "auto", "", 7),
    ],
)
async def test_stale_model_action_forwards_original_snapshot(
    monkeypatch, tmp_path, scope, operation, value, revision
):
    from agent_coder.codex.errors import Conflict

    base = ModelSettings("model-a", "low")
    current = ModelSettings("model-b", "high")

    session = SimpleNamespace(
        id="sid",
        revision=8,
        model_settings=current,
    )

    mgr = SimpleNamespace(
        effective_model_settings=AsyncMock(return_value=current),
        model_defaults=AsyncMock(return_value=current),
        set_model_settings=AsyncMock(side_effect=Conflict("Stale model settings")),
        set_next_effort=AsyncMock(side_effect=Conflict("Stale model settings")),
    )

    monkeypatch.setattr(menu.state, "STATE_PATH", tmp_path / "menu")
    monkeypatch.setattr(menu.rt, "manager", lambda: mgr)
    monkeypatch.setattr(menu.rt, "owner", lambda chat: chat)
    monkeypatch.setattr(menu.rt, "busy", lambda chat: False)
    monkeypatch.setattr(menu, "active_session", AsyncMock(return_value=session))

    action = menu.model_action_snapshot(
        f"model:{scope}:{operation}:{value}",
        base,
        revision,
    )

    with pytest.raises(Conflict, match="Stale model settings"):
        await menu.screen(1, action)

    if operation == "once":
        mgr.set_next_effort.assert_awaited_once_with(
            1,
            "sid",
            value or None,
            profile="default",
            expected_revision=revision,
            expected_settings=base,
        )
        mgr.set_model_settings.assert_not_awaited()
    else:
        chosen = (
            None
            if operation == "inherit"
            else ModelSettings()
            if operation == "auto"
            else ModelSettings(base.model, value)
        )

        mgr.set_model_settings.assert_awaited_once_with(
            1,
            chosen,
            profile="default",
            session_id="sid" if scope == "session" else None,
            expected_revision=revision,
            expected_settings=base,
        )
        mgr.set_next_effort.assert_not_awaited()

    mgr.effective_model_settings.assert_not_awaited()
    mgr.model_defaults.assert_not_awaited()
    assert not menu.retryable(action)
