"""Private, single-message navigation. Button capabilities expire on redraw."""

import asyncio
import os
import re
import secrets
from contextlib import suppress
from dataclasses import dataclass
from html import escape

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.telegram import codex_runtime as rt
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
    if message.chat.type != "private" or message.chat.id != rt.config.TELEGRAM_USER_ID:
        await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return
    async with lock:
        await show(message, text, reply_markup, reopen=True)


async def edit_panel(
    message, text, *, reply_markup=None, parse_mode="HTML", replace=False
):
    if message.chat.type != "private" or message.chat.id != rt.config.TELEGRAM_USER_ID:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return
    await show(
        message,
        text,
        reply_markup or InlineKeyboardMarkup(inline_keyboard=[]),
        replace=replace,
    )


async def active_session(chat: int, catalog=None):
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
    if not rt.manager().session_available(
        session, set(rt.manager().workspaces) if catalog is None else catalog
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
    from agent_coder.workspace_env import network_allowed

    context = f"👤 {escape(profile)} · {escape(model)} · {mode}"
    if session and network_allowed(
        session.workspace, mgr.writing(sid) and mgr.can_write(session.workspace)
    ):
        context += " · сеть разрешена"
    else:
        context += " · без сети"
    if session:
        context += f"\n📂 <code>{escape(str(session.workspace))}</code>"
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
            if mgr.writing(sid):
                text += (
                    "\n\n/worktree имя ветка\n/stage файл1 файл2\n/commit сообщение\n/bootstrap"
                    "\n/isolate имя ветка\n/test preflight|pytest|ruff"
                    "\n/autonomy [off]\n/integrate копия имя-review"
                )
        else:
            text += "\nСначала выбери сессию."
            add("💬 Сессии", "sessions")
    elif name in {
        "settings",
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
            add("⬅️ Назад", "back")
        elif name == "models":
            for item in models:
                add(("✅ " if item == model else "") + item, "model:" + item)
            if not models:
                text += (
                    "\nМодели задаются в TELEGRAM_CODEX_MODELS; сейчас настройки CLI."
                )
            add("⬅️ Назад", "back")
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
                    mgr.can_write(session.workspace) and session.status.value == "ready"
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
