"""Private, single-message navigation. Button capabilities expire on redraw."""

import asyncio
import os
import re
import secrets
from contextlib import suppress
from html import escape

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.telegram import codex_runtime as rt
from agent_coder.telegram import executor_state as state

lock = asyncio.Lock()
actions: dict[str, str] = {}


def consume(chat: int, mid: int, data: str) -> str:
    if state.pref(chat, "menu") != str(mid) or data not in actions:
        return ""
    action = actions[data]
    actions.clear()
    return action


async def show(message, text, markup, *, reopen: bool = False):
    chat = message.chat.id
    old_mid = state.pref(chat, "menu")
    mid = "" if reopen else old_mid
    mapping = {}
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            if data and data.startswith("ui:"):
                button.callback_data = "ui:" + secrets.token_hex(10)
                mapping[button.callback_data] = data[3:]
    kwargs = {"reply_markup": markup, "parse_mode": "HTML"}
    if mid:
        try:
            await message.bot.edit_message_text(
                text, chat_id=chat, message_id=int(mid), **kwargs
            )
        except TelegramBadRequest as exc:
            error = str(exc).lower()
            if "message is not modified" in error:
                pass
            elif "not found" in error or "can't be edited" in error:
                mid = ""
            else:
                raise
    if not mid:
        sent = await message.answer(text, **kwargs)
        state.update(chat, menu=str(sent.message_id))
    actions.clear()
    actions.update(mapping)

    # /start should be visible at the bottom of the chat, not silently edit
    # a menu far above it. Retire only the previous tracked menu after the
    # replacement was successfully sent and persisted.
    if reopen and old_mid and old_mid != state.pref(chat, "menu"):
        try:
            await message.bot.delete_message(chat_id=chat, message_id=int(old_mid))
        except TelegramAPIError:
            # Telegram can reject deletion of older messages. Disable its
            # buttons if possible; the old capabilities are already invalid.
            with suppress(TelegramAPIError):
                await message.bot.edit_message_reply_markup(
                    chat_id=chat, message_id=int(old_mid), reply_markup=None
                )


async def active_session(chat: int):
    """Never use a thread from another owner, profile or selected workspace."""
    from agent_coder.codex.errors import Conflict, NotFound

    sid = state.get_codex_session(chat)
    if not sid:
        return None
    try:
        session = await rt.manager().get_session(rt.owner(chat), sid)
    except (Conflict, NotFound):
        return None
    if not state.matches_project(chat, session.workspace):
        return None
    if (
        session.workspace not in rt.manager().workspaces
        or not session.workspace.is_dir()
    ):
        return None
    return session


async def screen(chat: int, action: str):
    """Codex-specific settings, resources and Git inside the common dashboard."""
    mgr = rt.manager()
    owner = rt.owner(chat)
    rows = []

    def add(label, cmd):
        rows.append([InlineKeyboardButton(text=label, callback_data="ui:" + cmd)])

    name, _, arg = action.partition(":")
    profile = state.pref(chat, "profile", "default")
    models = [
        m
        for m in os.getenv("TELEGRAM_CODEX_MODELS", "").split(",")
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", m)
    ]
    if name in {"profile", "model"}:
        if rt.busy(chat):
            raise ValueError("Task active")
        if name == "profile":
            mgr.select_profile(arg)
            state.update(
                chat,
                profile=arg,
                codex_session=state.pref(chat, "sid:" + arg),
                **{"sid:" + profile: state.get_codex_session(chat) or ""},
            )
            profile = arg
            mgr.model = state.pref(chat, "model:" + profile) or None
        elif arg in models:
            state.update(chat, **{"model:" + profile: arg})
            mgr.model = arg
        else:
            raise ValueError("Unknown model")
        name = "settings"

    session = await active_session(chat)
    sid = session.id if session else ""
    mode = "Workspace-write" if sid and mgr.writing(sid) else "Read-only"
    model = state.pref(chat, "model:" + profile, "CLI")
    context = f"👤 {escape(profile)} · {escape(model)} · {mode}"
    if name in {"stats", "limits"}:
        text = f"📊 <b>Ресурсы · Codex</b>\n{context}\n\n"
        try:
            text += escape(rt.report_limits(chat, await mgr.read_limits()))
        except Exception:
            text += "Лимиты недоступны. Обнови после завершения задач."
        add("🔄 Обновить лимиты", "stats")
    elif name == "git":
        text = "🔀 <b>Git · Codex</b>"
        if session:
            text += f"\n📂 {escape(session.workspace.name)}"
            add("Git status", "git:" + sid)
            add("Git diff", "diff:" + sid)
        else:
            text += "\nСначала выбери сессию."
            add("💬 Сессии", "sessions")
    elif name in {
        "settings",
        "current",
        "profiles",
        "write",
        "readonly",
        "review",
        "models",
    }:
        if name in {"write", "readonly"}:
            if rt.busy(chat) or not sid or arg != sid:
                raise ValueError("Session unavailable")
            await mgr.set_write(owner, sid, name == "write")
            return await screen(chat, "settings")
        if name == "review":
            target, revision = arg.split(":")
            if not sid or target != sid:
                raise ValueError("Session unavailable")
            await mgr.acknowledge_review(owner, target, revision=int(revision))
            return await screen(chat, "settings")

        text = f"⚙️ <b>Настройки · Codex</b>\n{context}"
        if name == "profiles":
            for key in mgr.profiles:
                add(
                    ("✅ " if key == profile else "") + key,
                    "settings" if key == profile else "profile:" + key,
                )
            try:
                await mgr.read_limits(auth_only=True)
                text += "\nChatGPT · вход подтверждён"
            except Exception:
                text += "\nВход не подтверждён или клиент занят. Используй CLI login."
            add("⬅️ Настройки", "settings")
        elif name == "models":
            for item in models:
                add(("✅ " if item == model else "") + item, "model:" + item)
            if not models:
                text += (
                    "\nМодели задаются в TELEGRAM_CODEX_MODELS; сейчас настройки CLI."
                )
            add("⬅️ Настройки", "settings")
        else:
            add("👤 Профиль", "profiles")
            add("🤖 Модель", "models")
            if session:
                text += f"\n📂 {escape(session.workspace.name)} · <code>{sid[:10]}</code> · {session.status.value}"
                if session.last_task_id:
                    last = await mgr.get_task(owner, session.last_task_id)
                    text += f"\nПоследняя задача · {last.status.value}"
                if mgr.writing(sid):
                    add("🔒 Вернуть Read-only", "readonly:" + sid)
                elif (
                    session.workspace in mgr.writable
                    and session.status.value == "ready"
                ):
                    add("Разрешить запись в проект", "write:" + sid)
                if session.status.value == "needs_review":
                    text += "\nПроверь файлы и результат прерванной задачи. Повтора не будет."
                    add("Проверено, разблокировать", f"review:{sid}:{session.revision}")
            else:
                add("💬 Сессии", "sessions")
    else:
        raise ValueError("Unknown Codex screen")
    add("🏠 Главная", "home")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def export_git(message, action: str) -> None:
    from aiogram.types import BufferedInputFile

    from agent_coder.telegram.codex_monitor import deliver, redact

    chat = message.chat.id
    kind, sid = action.split(":", 1)
    session = await active_session(chat)
    if not session or session.id != sid:
        raise ValueError
    content = redact(
        await rt.manager().changes(rt.owner(chat), sid, diff=kind == "diff")
    )
    if len(content) > 3000:
        await deliver(
            message.answer_document,
            BufferedInputFile(
                content.encode(),
                filename="changes.diff" if kind == "diff" else "status.txt",
            ),
        )
    else:
        await deliver(
            message.answer, content, parse_mode=None, disable_web_page_preview=True
        )
