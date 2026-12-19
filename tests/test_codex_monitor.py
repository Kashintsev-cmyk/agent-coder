import asyncio
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramRetryAfter

from agent_coder.telegram.codex_monitor import Monitor, answer, redact


async def test_progress_and_retry(monkeypatch):
    bot = AsyncMock()
    monitor = Monitor(bot, 1, "<repo>", "sid")
    monitor.task_id = "job"
    monitor.observe(
        {
            "method": "item/started",
            "params": {
                "item": {
                    "id": "a",
                    "type": "commandExecution",
                    "command": "hidden",
                    "commandActions": [{"type": "read"}],
                }
            },
        }
    )
    assert "Чтение файла" in monitor.render() and "hidden" not in monitor.render()
    monitor.observe({"method": "item/completed", "params": {"item": {"id": "a"}}})
    assert "Чтение" not in monitor.render()
    bot.send_message.side_effect = [
        TelegramRetryAfter(method=None, message="retry", retry_after=0),
        AsyncMock(),
    ]
    worker = asyncio.create_task(monitor.publish())
    while bot.send_message.await_count < 2:
        await asyncio.sleep(0)
    monitor.finish("completed")
    await worker
    assert "Готово" in monitor.render() and "&lt;repo&gt;" in monitor.render()


async def test_answer():
    bot = AsyncMock()
    await answer(bot, 1, "**test**\n```py\n1 < 2\n```")
    assert "<pre>" in bot.send_message.call_args.args[1]
    await answer(bot, 1, "x" * 13000)
    assert bot.send_document.await_count == 1
    assert "hiddenvalue" not in redact('{"access_token":"hiddenvalue"}')


def test_long_secret_filter():
    text = "z" * 250000
    assert redact(text) == text
    assert "private-value" not in redact("API_KEY=private-value")


import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_fails", [False, True])
async def test_run_codex_reasoning_delivery(monkeypatch, tmp_path, delivery_fails):
    from types import SimpleNamespace

    from agent_coder.telegram import codex_monitor
    from agent_coder.telegram.handlers import task

    bot = AsyncMock()

    session = SimpleNamespace(
        workspace=tmp_path,
        status=SimpleNamespace(value="ready"),
    )

    manager = SimpleNamespace(get_session=AsyncMock(return_value=session))

    monitor = SimpleNamespace(
        publish=AsyncMock(),
        finish=Mock(),
    )

    monkeypatch.setattr(task.codex_runtime, "manager", lambda: manager)
    monkeypatch.setattr(task.codex_runtime, "owner", lambda chat_id: chat_id)
    monkeypatch.setattr(codex_monitor, "Monitor", lambda *args: monitor)

    final_answer = AsyncMock()
    monkeypatch.setattr(codex_monitor, "answer", final_answer)

    if delivery_fails:
        bot.send_message.side_effect = RuntimeError("Delivery failed")

    async def execute(*args, **kwargs):
        callback = kwargs["on_reasoning"]
        await callback("   ")
        await callback("<test> " + "x" * 4000)
        return "Final answer", "completed"

    monkeypatch.setattr(task.codex_runtime, "execute", execute)

    await task._run_codex(bot, 1, "sid", "prompt", "request")

    final_answer.assert_awaited_once_with(bot, 1, "Final answer")
    monitor.finish.assert_called_once_with("completed")

    if delivery_fails:
        assert bot.send_message.await_count == 1
    else:
        assert bot.send_message.await_count == 3

        messages = [call.args[1] for call in bot.send_message.await_args_list]

        assert "&lt;test&gt;" in messages[0]
        assert "<test>" not in messages[0]

        for message in messages:
            assert "<blockquote expandable>" in message
            assert "</blockquote>" in message
            assert len(message) <= 4096

        for call in bot.send_message.await_args_list:
            assert call.kwargs["parse_mode"] == "HTML"
