"""GigaChat menu, laid out like the core agents' one (see core_menu).

GigaChat runs on the AgentLoop path, so a dialog here is an Agent Coder session.
"""

from __future__ import annotations

from html import escape
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.agent.session import Session
from agent_coder.llm.providers import LABELS, gigachat_issue, provider_models
from agent_coder.model_catalog import catalog
from agent_coder.telegram import executor_state as state


def _button(label: str, action: str) -> InlineKeyboardButton:
    from agent_coder.telegram.control_menu import button

    return button(label, action)


def dashboard(
    chat: int,
    session: Session | None,
    project: Path | None,
    *,
    running: bool,
    note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    model_id = session.model if session else state.provider_model(chat, "gigachat")
    model = catalog.get(model_id) if model_id else None
    issue = gigachat_issue()
    idle = "Не настроен" if issue else "Ожидание задачи"
    status = "Выполняется" if running else idle
    lines = [
        "⚡ <b>AGENT CODER 2.0</b>\n",
        f"📂 Проект: <b>{escape(project.name) if project else '—'}</b>",
        f"🧠 Исполнитель: <b>{LABELS['gigachat']}</b>",
        f"🤖 Модель: {escape(model.name) if model else '—'}",
    ]
    if model:
        lines.append(f"📐 Контекст модели: {model.context:,}".replace(",", " "))
    title = (session.title or session.id) if session else "новый"
    lines.append(f"💬 Диалог: {escape(title[:120])}")
    lines.append(f"📡 Статус: <b>{status}</b>")
    if issue:
        lines.append(f"⚠️ {escape(issue)}")
    lines.append("")
    if note:
        lines.append(note)
    if project is None:
        lines.append("Выбери проект.")
    elif session is None:
        lines.append("Начни новый диалог или выбери сессию.")
    else:
        lines.append("Отправь задачу текстом.")
    rows = [
        [_button("🤖 Модель", "giga_model"), _button("🆕 Новый диалог", "new_session")],
        [_button("💬 Сессии", "sessions"), _button("📂 Проекты", "projects")],
        [_button("⚡ Исполнители", "executors")],
        [_button("🔄 Обновить", "home")],
    ]
    if running:
        rows.insert(0, [_button("⏹ Остановить", "stop_agent")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def model_list(chat: int, session: Session | None) -> tuple[str, InlineKeyboardMarkup]:
    from agent_coder.telegram.control_menu import panel

    current = session.model if session else state.provider_model(chat, "gigachat")
    rows = [
        [
            _button(
                ("✅ " if m.id == current else "") + m.name,
                "giga_model_set:" + m.id,
            )
        ]
        for m in provider_models()
        if m.id.startswith("gigachat/")
    ]
    return f"🤖 <b>Модель</b> · {LABELS['gigachat']}", panel(rows)


def choose_model(chat: int, session: Session | None, model_id: str) -> None:
    """Remember the model for the chat and apply it to the open dialog."""
    if not model_id.startswith("gigachat/") or catalog.get(model_id) is None:
        raise ValueError("Unknown model")
    state.update(chat, gigachat_model=model_id)
    if session:
        session.set_model(model_id)
        session.save()
