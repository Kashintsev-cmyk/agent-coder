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
