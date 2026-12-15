"""Private, single-message navigation. Button capabilities expire on redraw."""

import asyncio
import os
import re
import secrets
from html import escape
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest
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


async def show(message, text, markup):
    chat = message.chat.id
    mid = state.pref(chat, "menu")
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
            if "not found" not in str(exc) and "can't be edited" not in str(exc):
                raise
            mid = ""
    if not mid:
        sent = await message.answer(text, **kwargs)
        state.update(chat, menu=str(sent.message_id))
    actions.clear()
    actions.update(mapping)


async def screen(chat: int, action: str):
    mgr = rt.manager()
    owner = rt.owner(chat)
    sid = state.get_codex_session(chat)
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
            raise ValueError
        if name == "profile":
            mgr.select_profile(arg)
            sid = state.pref(chat, "sid:" + arg)
            state.update(
                chat,
                profile=arg,
                codex_session=sid,
                **{"sid:" + profile: state.get_codex_session(chat) or ""},
            )
            profile = arg
            mgr.model = state.pref(chat, "model:" + profile) or None
        elif arg in models:
            state.update(chat, **{"model:" + profile: arg})
            mgr.model = arg
    text = f"Codex · Read-only · {escape(profile)} · {escape(state.pref(chat, 'model:' + profile, 'CLI'))}"
    if name == "profiles":
        for key in mgr.profiles:
            if key != profile:
                add(key, "profile:" + key)
        for model in models:
            add(model, "model:" + model)
        try:
            await mgr.read_limits(auth_only=True)
            text += "\nChatGPT · вход подтверждён"
        except Exception:
            text += "\nВход не подтверждён или клиент занят. Используй CLI login."

    if name == "limits":
        try:
            text += "\n" + rt.report_limits(chat, await mgr.read_limits())
        except Exception:
            text += "\nЛимиты недоступны. Обнови после завершения задач."
    if name == "create":
        session = await mgr.create_session(owner, Path(arg))
        sid = session.id
        state.set_codex_session(chat, sid)
    if name == "open":
        sid = (await mgr.get_session(owner, arg)).id
        state.set_codex_session(chat, sid)
    if name == "review":
        target, revision = arg.split(":")
        if target != sid:
            raise ValueError
        await mgr.acknowledge_review(owner, target, revision=int(revision))
    if name == "stop":
        await rt.cancel(chat, arg)
    if name in {"projects", "sessions"}:
        page = int(arg or 0)
        start = page * 9
        if name == "projects":
            text += " · Новая сессия"
            paths = mgr.workspaces
            for path in paths[start : start + 9]:
                add(f"＋ {path.parent.name}/{path.name}", "create:" + str(path))
            total = len(paths)
        else:
            sessions = await mgr.list_sessions(owner)
            for s in sessions[start : start + 9]:
                add(
                    f"{'✓ ' if sid == s.id else ''}{s.workspace.name} · {s.id[:8]} · {s.status.value}",
                    "open:" + s.id,
                )
            total = len(sessions)
        if page:
            add("←", f"{name}:{page - 1}")
        if start + 9 < total:
            add("→", f"{name}:{page + 1}")
    elif sid:
        s = await mgr.get_session(owner, sid)
        if name in {"write", "readonly"} and rt.busy(chat):
            raise ValueError
        if name in {"write", "readonly"} and arg == sid:
            await mgr.set_write(owner, sid, name == "write")
        add("Git status · файлы", "git:" + sid)
        add("Git diff", "diff:" + sid)
        if mgr.writing(sid):
            text = text.replace("Read-only", "WORKSPACE-WRITE", 1)
            add("Вернуть Read-only", "readonly:" + sid)
        elif s.workspace in mgr.writable:
            add("Разрешить запись в проект", "write:" + sid)
        text += (
            f"\n{escape(s.workspace.name)} · <code>{sid[:10]}</code> · {s.status.value}"
        )
        if s.last_task_id:
            last = await mgr.get_task(owner, s.last_task_id)
            text += f"\nПоследняя задача · {last.status.value}"
        if s.status.value == "needs_review":
            text += "\nПроверь файлы и результат прерванной задачи. Повтора не будет."
            add("Проверено, разблокировать", f"review:{sid}:{s.revision}")
    for (c, key), tid in list(rt._active.items()):
        if c == chat:
            add(f"⏹ {key[:8]} · задача {tid[:10]}", "stop:" + tid)
    add("📚 Сессии Codex", "sessions")
    add("＋ Новая сессия", "projects")
    add("Профиль и модель", "profiles")
    add("Лимиты Codex", "limits")
    add("Обновить", "home")
    add("Перейти в Agent Coder", "agent")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def export_git(message, action: str) -> None:
    from aiogram.types import BufferedInputFile

    from agent_coder.telegram.codex_monitor import deliver, redact

    chat = message.chat.id
    kind, sid = action.split(":", 1)
    if state.get_codex_session(chat) != sid:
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
