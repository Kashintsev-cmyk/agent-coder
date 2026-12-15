import asyncio
from unittest.mock import AsyncMock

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
