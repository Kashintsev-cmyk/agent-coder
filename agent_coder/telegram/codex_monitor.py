"""One Telegram status message, independent of the protocol reader."""

import asyncio
import contextlib
import time
from html import escape

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

STATUS = {
    "completed": "Готово",
    "failed": "Ошибка",
    "cancelled": "Отменено",
    "interrupted": "Остановлено",
    "unknown": "Требуется проверка",
}


from agent_coder.telegram.delivery import answer, deliver, redact  # noqa: F401


class Monitor:
    def __init__(self, bot, chat_id: int, project: str, session: str):
        self.bot = bot
        self.chat_id = chat_id
        self.header = f"⚡ <b>Codex</b> · {escape(redact(project)[:80])}\nСессия <code>{escape(session[:10])}</code>"
        self.started = time.monotonic()
        self.task_id = ""
        self.operations: dict[str, str] = {}
        self.done = asyncio.Event()
        self.final = ""
        self.elapsed = 0

    def observe(self, event: dict) -> None:
        item = event.get("params", {}).get("item") or {}
        key = item.get("id")
        if not key:
            return
        if event["method"] == "item/completed":
            self.operations.pop(key, None)
        elif event["method"] == "item/started":
            if item.get("type") == "fileChange":
                self.operations[key] = "Изменение файлов"
            elif item.get("type") == "commandExecution":
                actions = item.get("commandActions") or []
                kind = actions[0].get("type") if len(actions) == 1 else None
                self.operations[key] = {
                    "read": "Чтение файла",
                    "search": "Поиск",
                    "listFiles": "Список файлов",
                }.get(str(kind), "Выполнение команды")

    def render(self) -> str:
        elapsed = self.elapsed if self.final else int(time.monotonic() - self.started)
        operation = next(reversed(self.operations.values()), "")
        state = self.final or operation or ("Выполняется" if self.task_id else "Запуск")
        return f"{self.header}\n{escape(state)} · {elapsed // 60:02}:{elapsed % 60:02}"

    def finish(self, status: str) -> None:
        self.elapsed = int(time.monotonic() - self.started)
        self.final = STATUS.get(status, status)
        self.done.set()

    async def publish(self) -> None:
        message = None
        while True:
            markup = None
            if self.task_id and not self.final:
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⏹ Остановить",
                                callback_data=f"cxstop:{self.task_id}",
                            )
                        ]
                    ]
                )
            final = self.final
            try:
                if message is None:
                    message = await self.bot.send_message(
                        self.chat_id,
                        self.render(),
                        reply_markup=markup,
                        parse_mode="HTML",
                    )
                else:
                    await message.edit_text(
                        self.render(), reply_markup=markup, parse_mode="HTML"
                    )
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
                continue
            except TelegramBadRequest:
                if message is None:
                    return
            if final:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.done.wait(), 2)
