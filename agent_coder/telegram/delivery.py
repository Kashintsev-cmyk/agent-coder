"""Доставка ответа агента в Telegram: маскировка, разбивка, файл для длинного."""

import asyncio
import re

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile

from agent_coder.log_safety import mask_secrets
from agent_coder.telegram.formatting import to_telegram_html
from agent_coder.telegram.text_chunks import split_text


def redact(text: str) -> str:
    text = mask_secrets(text.replace("\0", ""))
    text = re.sub(
        r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
        "[скрыто]",
        text,
    )
    text = re.sub(
        r"(?i)(?:bearer\s+|(?:token|password|secret|api[_-]?key|authorization)[\"']?\s*[:=]\s*)[^\n]+",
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
            BufferedInputFile(text.encode(), filename="answer.md"),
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
