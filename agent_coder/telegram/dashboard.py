"""HTML dashboard for the Telegram development interface."""

from __future__ import annotations

from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_coder.agent.session import Session


def render_dashboard(
    session: Session | None, *, running: bool, executor: str = "agent"
) -> str:
    """Render only observed state; never expose another chat's session."""
    project = (session.project or Path(session.workspace).name) if session else "—"
    title = (session.title or session.id) if session else "—"
    model = session.model if session else "—"
    status = "Выполняется" if running else "Ожидание задачи"
    if executor == "codex":
        model = "Настройки Codex"
        title = "Отдельная сессия Codex"
    engine = "Codex · Read-only" if executor == "codex" else "Agent Coder"
    return (
        "⚡ <b>AGENT CODER 2.0</b>\n"
        "Development Control Center\n\n"
        f"📂 Проект: <b>{escape(project[:120])}</b>\n"
        f"🧠 Исполнитель: {engine}\n"
        f"🤖 Модель: {escape(model[:120])}\n"
        f"💬 Сессия: {escape(title[:120])}\n"
        f"📡 Статус: <b>{status}</b>\n\n"
        "Выбери проект или отправь задачу в активную сессию."
    )


def render_executors(
    session: Session | None, *, executor: str = "agent", codex_available: bool = False
) -> str:
    """Show executor availability and the actual selected model."""
    model = escape(session.model[:120]) if session else "GPT-6.2 (по умолчанию)"
    agent_status = "активен" if executor == "agent" else "не выбран"
    codex_status = (
        ("активен" if executor == "codex" else "доступен")
        if codex_available
        else "отключён"
    )
    return (
        "⚡ <b>ИСПОЛНИТЕЛИ</b>\n\n"
        "🟢 <b>Agent Coder</b>\n"
        "RouterAI · AgentLoop\n"
        f"🤖 Модель: {model}\n"
        "🎛 Выбор модели: ручной\n"
        f"Статус: {agent_status}\n\n"
        "⚪ <b>OpenAI Codex</b>\n"
        "ChatGPT · App Server\n"
        "👤 Профиль: Default\n"
        "🔒 Режим: Read-only\n"
        f"Статус: {codex_status}\n\n"
        "Настройки исполнителей независимы."
    )
