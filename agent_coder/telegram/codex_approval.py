"""One private message per native request, bound to live task and profile."""

import asyncio
import secrets

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.codex.models import CodexSession
from agent_coder.telegram import codex_runtime as rt
from agent_coder.telegram.codex_monitor import deliver, redact

pending: dict[str, tuple[CodexSession, str, int, asyncio.Future[bool]]] = {}


async def ask(bot, s: CodexSession, tid: str, op: str) -> bool:
    chat = int(s.owner.user_id)
    if s.owner != rt.owner(chat) or redact(op) != op:
        return False
    token = secrets.token_hex(16)
    future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"cxapprove:{token}:{choice}"
                )
                for label, choice in [
                    ("Разрешить один раз", "yes"),
                    ("Отклонить", "no"),
                ]
            ]
        ]
    )
    text = f"Codex · {s.profile_id} · задача {tid[:10]}\n{redact(str(s.workspace))}\n{op}\nОдин запрос · до 90 с"
    sent = await deliver(
        bot.send_message, chat, text, parse_mode=None, reply_markup=markup
    )
    pending[token] = (s, tid, sent.message_id, future)
    try:
        return await future
    finally:
        pending.pop(token, None)


def resolve(chat: int, mid: int, data: str) -> bool:
    _, token, choice = data.split(":", 2)
    if token not in pending or choice not in {"yes", "no"}:
        return False
    s, tid, message, future = pending[token]
    if (
        mid != message
        or future.done()
        or str(chat) != s.owner.user_id
        or rt.owner(chat) != s.owner
        or rt.manager().profile != s.profile_id
        or rt._active.get((chat, s.id)) != tid
    ):
        return False
    pending.pop(token)
    future.set_result(choice == "yes")
    return True
