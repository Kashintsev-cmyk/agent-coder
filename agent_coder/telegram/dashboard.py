"""HTML dashboard for the Telegram development interface."""

from __future__ import annotations

from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_coder.agent.session import Session


def render_dashboard(session: Session | None, *, running: bool) -> str:
    """Render only observed state; never expose another chat's session."""
    project = (session.project or Path(session.workspace).name) if session else "—"
    title = (session.title or session.id) if session else "—"
    model = session.model if session else "—"
    status = "Выполняется" if running else "Ожидание задачи"
    return (
        "⚡ <b>AGENT CODER 2.0</b>\n"
        "Development Control Center\n\n"
        f"📂 Проект: <b>{escape(project[:120])}</b>\n"
        "🧠 Исполнитель: Agent Coder\n"
        f"🤖 Модель: {escape(model[:120])}\n"
        f"💬 Сессия: {escape(title[:120])}\n"
        f"📡 Статус: <b>{status}</b>\n\n"
        "Выбери проект или отправь задачу в активную сессию."
    )


def render_executors(session: Session | None) -> str:
    """Show executor availability and the actual selected model."""
    model = escape(session.model[:120]) if session else "GPT-6.2 (по умолчанию)"
    return (
        "⚡ <b>ИСПОЛНИТЕЛИ</b>\n\n"
        "🟢 <b>Agent Coder</b>\n"
        "RouterAI · AgentLoop\n"
        f"🤖 Модель: {model}\n"
        "🎛 Выбор модели: ручной\n"
        "Статус: активен\n\n"
        "⚪ <b>OpenAI Codex</b>\n"
        "ChatGPT · App Server\n"
        "👤 Профиль: Default\n"
        "🔒 Режим: Read-only\n"
        "Статус: подключается\n\n"
        "Настройки исполнителей независимы."
    )
