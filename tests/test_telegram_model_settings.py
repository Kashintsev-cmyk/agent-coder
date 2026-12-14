from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder.telegram import keyboards
from agent_coder.telegram.handlers import session_menu


@pytest.mark.parametrize(
    ("builder", "prefix", "levels"),
    [
        (
            keyboards.reasoning_keyboard,
            "setreason",
            ["none", "low", "medium", "high", "xhigh", "max"],
        ),
        (
            keyboards.reasoning_keyboard,
            "setreason",
            ["low", "medium", "high"],
        ),
        (
            keyboards.verbosity_keyboard,
            "setverbosity",
            ["low", "medium", "high"],
        ),
    ],
)
@pytest.mark.parametrize("current", ["", "low"])
def test_settings_keyboard_has_only_supported_levels(builder, prefix, levels, current):
    keyboard = builder(current, levels=levels)
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    assert [button.callback_data for button in buttons] == [
        *(f"{prefix}:{level}" for level in levels),
        "session_back",
    ]
    assert all("Не задано" not in button.text for button in buttons)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "callback"),
    [
        (session_menu.cb_setreason, "setreason:unset"),
        (session_menu.cb_setverbosity, "setverbosity:unset"),
    ],
)
async def test_legacy_unset_callback_is_rejected(monkeypatch, handler, callback):
    session = Mock(model="openai/gpt-6-luna")
    monkeypatch.setattr(session_menu, "_get_active_session", lambda _: session)
    monkeypatch.setattr(
        session_menu.catalog,
        "get",
        lambda _: SimpleNamespace(
            reasoning_effort=True,
            verbosity=True,
            reasoning_levels=["none", "low", "medium", "high"],
        ),
    )
    query = SimpleNamespace(
        data=callback,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=1),
            edit_text=AsyncMock(),
        ),
        answer=AsyncMock(),
    )

    await handler(query)

    session.set_reasoning.assert_not_called()
    session.set_verbosity.assert_not_called()
    session.save.assert_not_called()
    query.message.edit_text.assert_not_awaited()
    query.answer.assert_awaited_once()
    assert query.answer.call_args.kwargs["show_alert"] is True
