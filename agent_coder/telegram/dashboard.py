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
    status = "Выполняется" if running else "Ожидание задачи"
    if not project and not session:
        hint = "Выбери проект → сессию."
    elif not session:
        hint = "Выбери или создай сессию."
    else:
        hint = "Отправь задачу текстом."
    return (
        "⚡ <b>AGENT CODER 2.0</b>\n\n"
        f"📂 Проект: <b>{escape(project_name[:120])}</b>\n"
        f"🧠 Исполнитель: <b>{engine}</b>\n"
        f"🤖 Модель: {escape(model[:120])}\n"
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
    from agent_coder.llm.providers import gigachat_issue

    issue = gigachat_issue()
    giga_status = "выбран" if executor == "gigachat" else "доступен"
    if issue:
        prefix = "выбран · " if executor == "gigachat" else ""
        giga_status = f"{prefix}не настроен: {escape(issue)}"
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
        "ChatGPT · ядро v1"
        + "\n\n<b>Claude Code</b> · "
        + ("выбран" if executor == "claude" else "доступен")
        + "\nподписка · ядро v1"
        + f"\n\n<b>GigaChat</b> · {giga_status}"
    )
