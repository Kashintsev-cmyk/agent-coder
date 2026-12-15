"""One Telegram status message, independent of the protocol reader."""

import asyncio
import contextlib
import re
import time
from html import escape

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.log_safety import mask_secrets
from agent_coder.telegram.formatting import to_telegram_html
from agent_coder.telegram.text_chunks import split_text

STATUS = {
    "completed": "Готово",
    "failed": "Ошибка",
    "cancelled": "Отменено",
    "interrupted": "Остановлено",
    "unknown": "Требуется проверка",
}


def redact(text: str) -> str:
    text = mask_secrets(text.replace("\0", ""))
    text = re.sub(
        r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[скрыто]",
        text,
    )
    text = re.sub(
        r"(?i)(?:bearer\s+|[\w.-]*(?:token|password|secret|api[_-]?key|authorization)[\"']?\s*[:=]\s*)[^\n]+",
        "[скрыто]",
        text,
    )
    return re.sub(
        r"\b\d{7,}:\S{20,}|\beyJ[\w-]+\.[\w.-]+|\bgh[pousr]_\w{16,}", "[скрыто]", text
    )


async def deliver(call, *args, **kwargs):
    for attempt in range(3):
        try:
            return await call(*args, **kwargs)
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(exc.retry_after)


async def answer(bot, chat_id: int, text: str) -> None:
    text = redact(text)
    if len(text) > 12000 or (len(text) > 1800 and "```" in text):
        await deliver(
            bot.send_document,
            chat_id,
            BufferedInputFile(text.encode(), filename="codex.md"),
        )
        return
    for part in split_text(text):
        if not part.strip():
            continue
        try:
            await deliver(
                bot.send_message,
                chat_id,
                to_telegram_html(part),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except TelegramBadRequest:
            await deliver(
                bot.send_message,
                chat_id,
                part,
                parse_mode=None,
                disable_web_page_preview=True,
            )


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
