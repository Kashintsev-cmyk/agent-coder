"""HTML dashboard for the Telegram development interface."""

from __future__ import annotations

from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

from agent_coder.config import config

if TYPE_CHECKING:
    from agent_coder.agent.session import Session


def render_dashboard(
    session: Session | None,
    *,
    running: bool,
    executor: str = "agent",
    project: Path | None = None,
    codex_session: str | None = None,
    profile: str = "default",
    codex_model: str = "CLI",
    writing: bool = False,
    codex_available: bool = True,
    status_detail: str = "",
) -> str:
    """Render observed state of the selected executor only."""
    project_name = (
        project.name
        if project
        else (session.project or Path(session.workspace).name)
        if session
        else "—"
    )
    title = (session.title or session.id) if session else "—"
    model = session.model if session else config.DEFAULT_MODEL_ID
    mode = "Единый рабочий режим"
    from agent_coder.llm.providers import LABELS, default_model

    engine = LABELS.get(executor, "Agent Coder")
    if session is None and default_model(executor):
        model = default_model(executor) or model
    details = ""
    if executor == "codex":
        engine = "OpenAI Codex"
        model = codex_model
        title = codex_session or "Не выбрана"
        mode = "Workspace-write" if writing else "Read-only"
        details = f"👤 Профиль: {escape(profile[:100])}\n"
    status = "Выполняется" if running else "Ожидание задачи"
    if executor == "codex" and not codex_available:
        status = "Codex недоступен"
    elif status_detail:
        status = status_detail
    if not project and not session:
        hint = "Выбери проект → сессию."
    elif (executor == "codex" and not codex_session) or (
        executor != "codex" and not session
    ):
        hint = "Выбери или создай сессию."
    else:
        hint = "Отправь задачу текстом."
    return (
        "⚡ <b>AGENT CODER 2.0</b>\n\n"
        f"📂 Проект: <b>{escape(project_name[:120])}</b>\n"
        f"🧠 Исполнитель: <b>{engine}</b>\n"
        f"🤖 Модель: {escape(model[:120])}\n"
        f"{details}"
        f"💬 Сессия: {escape(title[:120])}\n"
        f"🔒 Режим: {mode}\n"
        f"📡 Статус: <b>{escape(status)}</b>\n\n" + hint
    )


def render_executors(
    session: Session | None,
    *,
    executor: str = "agent",
    codex_available: bool = False,
) -> str:
    model = session.model if session else config.DEFAULT_MODEL_ID
    agent_status = "выбран" if executor == "agent" else "доступен"
    codex_status = (
        ("выбран" if executor == "codex" else "доступен")
        if codex_available
        else "недоступен"
    )
    return (
        "⚡ <b>ИСПОЛНИТЕЛИ</b>\n\n"
        f"<b>Agent Coder</b> · {agent_status}\n"
        f"RouterAI · {escape(model[:120])}\n\n"
        f"<b>OpenAI Codex</b> · {codex_status}\n"
        "ChatGPT · App Server"
        + "\n\n<b>Claude Code</b> · "
        + ("выбран" if executor == "claude" else "доступен")
        + "\nподписка · ядро v1"
        + "\n<b>GigaChat</b> · "
        + ("выбран" if executor == "gigachat" else "доступен")
    )
