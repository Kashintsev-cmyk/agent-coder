from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder.telegram import codex_menu as menu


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
    text, kb = await menu.screen(1, "projects")
    await menu.show(msg, text, kb)
    key = kb.inline_keyboard[0][0].callback_data
    assert not menu.consume(1, 8, key)
    assert menu.consume(1, 7, key) == "create:" + str(tmp_path)
    assert not menu.consume(1, 7, key)
    await menu.show(msg, *await menu.screen(1, "home"))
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
    monkeypatch.setattr(menu.rt, "manager", lambda: mgr)
    monkeypatch.setattr(menu.rt, "busy", lambda c: True)
    menu.state.set_codex_session(1, "a")
    for action in ["profile:b", "write:a"]:
        with pytest.raises(ValueError):
            await menu.screen(1, action)
    mgr.select_profile.assert_not_called()
    mgr.set_write.assert_not_called()
