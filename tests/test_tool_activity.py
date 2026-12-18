from unittest.mock import AsyncMock

import pytest

from agent_coder.agent.loop import AgentLoop
from agent_coder.llm.types import ToolCall
from agent_coder.telegram.handlers.runner import _TaskRunner
from agent_coder.tools.registry import ToolExecutionResult, ToolStatus
from agent_coder.ui.tool_activity import tool_detail


def test_details_do_not_include_non_command_arguments():
    call = ToolCall("1", "write_file", {"content": "private content"})
    assert tool_detail(call, ToolStatus.SUCCESS_CHANGED, None) == (
        "write_file — выполнено"
    )


@pytest.mark.asyncio
async def test_telegram_activity_keeps_tool_output_out_of_chat():
    bot = AsyncMock()
    runner = _TaskRunner(bot, 100, 10)
    loop = object.__new__(AgentLoop)
    loop.events = runner.events()
    call = ToolCall("1", "run_command", {"command": "pytest -q"})
    await loop.events.on_tool_call(call)
    live_text = bot.edit_message_text.await_args.kwargs["text"]
    assert "Выполняю команду" in live_text
    assert "pytest" not in live_text

    await loop._emit_tool_result(
        call, ToolExecutionResult("private stdout", ToolStatus.ERROR, exit_code=1)
    )
    await runner.finish()
    assert list(runner.details) == ["run_command: pytest -q — ошибка, код 1"]
    assert runner.buffer == []
    assert "private stdout" not in str(bot.mock_calls)
    markup = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Детали"
