"""Движок панелей Telegram: одно меню, токены кнопок, навигация назад."""

import asyncio
import secrets
from contextlib import suppress
from dataclasses import dataclass

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.config import config
from agent_coder.telegram import executor_state as state
from agent_coder.telegram import state as tg_state

lock = asyncio.Lock()
actions: dict[str, str] = {}


@dataclass
class Frame:
    route: str
    text: str
    markup: InlineKeyboardMarkup
    context: tuple


# The bot serves one private owner. Keep the trail as short-lived as its tokens.
trail: list[Frame] = []


def selection(chat: int) -> tuple:
    executor = state.get_executor(chat)
    sid = (
        state.get_codex_session(chat)
        if executor == "codex"
        else tg_state.get_active_session(chat)
    )
    return chat, executor, state.get_project(chat), state.pref(chat, "profile"), sid


def consume(chat: int, mid: int, data: str) -> str:
    if not trail or state.pref(chat, "menu") != str(mid) or data not in actions:
        return ""
    if actions[data] != "home" and trail[-1].context != selection(chat):
        return ""
    return actions.pop(data)


def retryable(action: str) -> bool:
    """Only restore read-only buttons after a failed render."""
    if action.startswith("panel:"):
        return action.removeprefix("panel:").partition(":")[0] in {
            "menu_model",
            "menu_reasoning",
            "menu_verbosity",
            "info",
            "history",
            "hist_md",
            "cost",
            "srv_grp",
            "srv",
        } or action.startswith(("panel:mig:dry:", "panel:mig:diff:"))
    return action.partition(":")[0] in {
        "home",
        "back",
        "projects",
        "sessions",
        "settings",
        "help",
        "stats",
        "tasks",
        "executors",
        "git",
        "profiles",
        "models",
        "agent_git",
        "diff",
        "current",
    }


def navigation(markup, route):
    rows = markup.inline_keyboard
    if route == "home":
        return
    for row in rows:
        row[:] = [
            b
            for b in row
            if b.callback_data
            not in {"ui:home", "ui:back", "session_back", "srv_back", "back"}
        ]
    rows[:] = [row for row in rows if row]
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Назад", callback_data="ui:back"),
            InlineKeyboardButton(text="🏠 Главная", callback_data="ui:home"),
        ]
    )


async def show(
    message,
    text,
    markup,
    *,
    reopen: bool = False,
    route: str = "",
    back: bool = False,
    reset: bool = False,
    replace: bool = False,
):
    chat = message.chat.id
    old_mid = state.pref(chat, "menu")
    mid = "" if reopen else old_mid
    history = [] if reset or reopen or route == "home" else trail.copy()
    if back:
        history = history[:-2]
    elif history and (
        replace
        or (route and route.partition(":")[0] == history[-1].route.partition(":")[0])
    ):
        history.pop()
    navigation(markup, route)
    frame = Frame(route, text, markup.model_copy(deep=True), selection(chat))
    mapping = {}
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            if data:
                button.callback_data = "ui:" + secrets.token_hex(10)
                if data == "sessions":
                    data = "ui:sessions"
                mapping[button.callback_data] = (
                    data[3:] if data.startswith("ui:") else "panel:" + data
                )
    kwargs = {"reply_markup": markup, "parse_mode": "HTML"}
    if mid:
        try:
            await message.bot.edit_message_text(
                text, chat_id=chat, message_id=int(mid), **kwargs
            )
        except TelegramBadRequest as exc:
            error = str(exc).lower()
            if "not found" in error or "can't be edited" in error:
                mid = ""
            else:
                raise
    if not mid:
        sent = await message.answer(text, **kwargs)
        state.update(chat, menu=str(sent.message_id))
    trail[:] = [*history[-31:], frame]
    actions.clear()
    actions.update(mapping)

    # Commands should be visible at the bottom of the chat, not silently edit
    # a menu far above it. Retire only the previous tracked menu after the
    # replacement was successfully sent and persisted.
    if old_mid and old_mid != state.pref(chat, "menu"):
        try:
            await message.bot.delete_message(chat_id=chat, message_id=int(old_mid))
        except TelegramAPIError:
            # Telegram can reject deletion of older messages. Disable its
            # buttons if possible; the old capabilities are already invalid.
            with suppress(TelegramAPIError):
                await message.bot.edit_message_reply_markup(
                    chat_id=chat, message_id=int(old_mid), reply_markup=None
                )


async def open_panel(message, text, *, reply_markup, parse_mode="HTML"):
    if message.chat.type != "private" or message.chat.id != config.TELEGRAM_USER_ID:
        await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return
    async with lock:
        await show(message, text, reply_markup, reopen=True)


async def edit_panel(
    message, text, *, reply_markup=None, parse_mode="HTML", replace=False
):
    if message.chat.type != "private" or message.chat.id != config.TELEGRAM_USER_ID:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return
    await show(
        message,
        text,
        reply_markup or InlineKeyboardMarkup(inline_keyboard=[]),
        replace=replace,
    )
