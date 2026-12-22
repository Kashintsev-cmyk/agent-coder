"""Common private-chat navigation; executor-specific actions stay in their adapters."""

from __future__ import annotations

from html import escape
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.agent.session import Session, format_stats
from agent_coder.llm.providers import LABELS, executor_for
from agent_coder.telegram import executor_state as state
from agent_coder.telegram import giga_menu, keyboards, panels
from agent_coder.telegram import state as tg_state
from agent_coder.telegram.commands_registry import render_help_text
from agent_coder.telegram.dashboard import render_dashboard, render_executors
from agent_coder.telegram.handlers.project_utils import (
    _new_agent_session,
    _workspace_allowed,
)
from agent_coder.telegram.handlers.shared import (
    _list_projects,
    _running,
    _session_summary,
)
from agent_coder.telegram.renderer import html_escape

PAGE_SIZE = 8


def button(label: str, action: str) -> InlineKeyboardButton:
    # Long/sensitive payloads are converted to short opaque capabilities by show().
    return InlineKeyboardButton(text=label, callback_data="ui:" + action)


def panel(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [button("🏠 Главная", "home")]])


def agent_running(chat: int) -> bool:
    task = _running.get(chat)
    return task is not None and not task.done()


def agent_session(chat: int) -> Session | None:
    sid = tg_state.get_active_session(chat)
    session = Session.load(sid) if sid else None
    return (
        session
        if session
        and session.chat_id == chat
        and executor_for(session.model) == state.get_executor(chat)
        and state.matches_project(chat, session.workspace)
        else None
    )


def projects() -> list[Path]:
    paths = _list_projects()
    return [p for p in paths if p.is_dir() and _workspace_allowed(p)[0]]


def page_rows(items, page: int, name: str):
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    rows = [[item] for item in items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]]
    nav = []
    if page:
        nav.append(button("◀", f"{name}:{page - 1}"))
    if page + 1 < pages:
        nav.append(button("▶", f"{name}:{page + 1}"))
    if nav:
        rows.append(nav)
    return rows, f"{page + 1}/{pages}"


def context(chat: int):
    """Restore a pre-upgrade project selection from the agent session, once."""
    agent = agent_session(chat)
    project = state.get_project(chat)
    if project is None and agent and Path(agent.workspace).is_dir():
        state.set_project(chat, Path(agent.workspace))
        project = state.get_project(chat)
    return project, agent


async def screen(chat: int, action: str):
    executor = state.get_executor(chat)
    project, agent = context(chat)
    name, _, arg = action.partition(":")
    if name in {"agent", "codex", "claude", "gigachat"}:
        if name != executor:
            if agent_running(chat):
                raise ValueError("Task active")
            if name == "codex" and not state.codex_cli_available():
                raise ValueError("Codex unavailable")
            state.set_executor(chat, name)  # type: ignore[arg-type]
        return await screen(chat, "home")

    if executor in ("claude", "codex") and (name == "home" or name.startswith("core_")):
        from agent_coder.telegram import core_menu

        return core_menu.screen(chat, executor, name, arg, project)

    if name == "project":
        path = Path(arg).resolve(strict=True)
        if path not in projects():
            raise ValueError("Project no longer available")
        if agent_running(chat):
            raise ValueError("Agent task active")
        state.set_project(chat, path)
        return await screen(chat, "sessions")

    if executor == "gigachat":
        if name == "giga_model":
            return giga_menu.model_list(chat, agent)
        if name == "giga_model_set":
            if agent_running(chat):
                raise ValueError("Agent task active")
            giga_menu.choose_model(chat, agent, arg)
            return await screen(chat, "home")
        if name == "home" or (name == "new_session" and project is None):
            return giga_menu.dashboard(
                chat, agent, project, running=agent_running(chat)
            )

    if name == "new_session":
        if not project or not project.is_dir() or not _workspace_allowed(project)[0]:
            raise ValueError("Select a project first")
        if agent_running(chat):
            raise ValueError("Agent task active")
        _new_agent_session(chat, project)
        return await screen(chat, "home")

    if name == "open_agent":
        if agent_running(chat):
            raise ValueError("Agent unavailable")
        local_session = Session.load(arg)
        if (
            local_session is None
            or local_session.chat_id != chat
            or executor_for(local_session.model) != executor
            or not state.matches_project(chat, local_session.workspace)
            or not Path(local_session.workspace).is_dir()
            or not _workspace_allowed(Path(local_session.workspace))[0]
        ):
            raise ValueError("Session unavailable")
        state.set_project(chat, Path(local_session.workspace))
        tg_state.set_active_session(chat, local_session.id)
        return await screen(chat, "current")

    if name == "home":
        return render_dashboard(
            agent,
            project=project,
            running=agent_running(chat),
            executor=executor,
        ), keyboards.dashboard_keyboard()

    engine = LABELS.get(executor, executor.title())

    if name == "executors":
        return render_executors(
            agent, executor=executor, codex_available=state.codex_cli_available()
        ), keyboards.executors_keyboard(
            executor, codex_available=state.codex_cli_available()
        )

    if name == "projects":
        paths = projects()
        rows, number = page_rows(
            [
                button(
                    ("✅ " if p == project else "📁 ") + f"{p.parent.name}/{p.name}",
                    "project:" + str(p),
                )
                for p in paths
            ],
            int(arg or 0),
            "projects",
        )
        text = "📂 <b>Проекты</b> · " + number
        if not paths:
            text += "\nНет доступных каталогов."
        text += "\n\nСоздание проекта: /new · клонирование: /clone"
        return text, panel(rows)

    if name == "sessions":
        items = []
        for local_session in Session.list_all(chat_id=chat):
            if executor_for(
                local_session.model
            ) != executor or not state.matches_project(chat, local_session.workspace):
                continue
            items.append(
                button(
                    ("✅ " if agent and agent.id == local_session.id else "💬 ")
                    + (local_session.title or local_session.id)[:55],
                    "open_agent:" + local_session.id,
                )
            )
        rows, number = page_rows(items, int(arg or 0), "sessions")
        # Агенты ядра ведут один диалог на проект: новый — через меню агента.
        if (
            executor not in ("claude", "codex")
            and project
            and project.is_dir()
            and _workspace_allowed(project)[0]
        ):
            rows.insert(0, [button("＋ Новая сессия", "new_session")])
        rows.append([button("📂 Выбрать проект", "projects")])
        scope = escape(project.name) if project else "Все проекты"
        return (
            f"💬 <b>Сессии · {engine}</b> · {number}\n📂 {scope}"
            + ("\nСессий пока нет." if not items else ""),
            panel(rows),
        )

    if name == "help":
        return (
            "❓ <b>Справка</b>\n\nПроект → сессия → задача.\n"
            "Исполнитель выбирается вручную. Истории независимы.\n\n"
            + render_help_text(),
            panel([]),
        )

    if name == "tasks":
        rows = []
        text = "📋 <b>Задачи</b>"
        if agent_running(chat):
            text += f"\n{engine} · выполняется"
            rows.append([button(f"⏹ Остановить {engine}", "stop_agent")])
        from agent_coder.telegram import core_task

        if core_task.running(chat):
            text += "\nАгент ядра · выполняется"
            rows.append([button("⏹ Остановить агента", "stop_core")])
        if not rows:
            text += "\nНет активных задач"
        rows.append([button("🔄 Обновить", "tasks")])
        return text, panel(rows)

    if name == "stop_core":
        from agent_coder.telegram import core_task

        core_task.cancel(chat)
        return await screen(chat, "tasks")

    if name == "stop_agent":
        task = _running.get(chat)
        if task and not task.done() and not task.cancelling():
            task.cancel()
        return await screen(chat, "tasks")

    if name == "current":
        text = f"💬 <b>Текущая сессия · {engine}</b>\n"
        if project:
            text += f"📂 <code>{escape(str(project))}</code>\n"
        rows = [[button("💬 Сессии", "sessions"), button("📋 Задачи", "tasks")]]
        if agent:
            reasoning, verbosity, tier = agent.effective_model_settings()
            settings_line = (
                ""
                if executor == "gigachat"
                else f"Reasoning: {escape(reasoning or '—')} · Verbosity: {escape(verbosity or '—')} · Tier: {escape(tier or '—')}\n"
            )
            usage = agent.total_usage
            text += (
                f"{_session_summary(agent)}\nМодель: <code>{escape(agent.model)}</code>\n"
                f"{settings_line}"
                f"YOLO: {'вкл' if agent.yolo else 'выкл'} · {'Выполняется' if agent_running(chat) else 'Нет активной задачи'}\n"
                f"Запросов: {agent.request_count} · Токены: {usage.input_tokens} вход / {usage.output_tokens} выход"
            )
            if agent.task_state.get("id"):
                text += f"\nЗадача: <code>{escape(str(agent.task_state['id']))}</code>"
            return text, keyboards.session_menu_keyboard(agent)
        text += "Нет активной сессии."
        return text, panel(rows)

    if name == "stats":
        return (
            f"📊 <b>Ресурсы · {engine}</b>\n"
            + (
                f"<pre>{html_escape(format_stats(agent))}</pre>"
                if agent
                else "Нет активной сессии."
            ),
            panel([]),
        )
    if name == "settings":
        if agent:
            return (
                f"⚙️ <b>Настройки · {engine}</b>\n💬 {escape(agent.title or agent.id)}",
                keyboards.session_menu_keyboard(agent),
            )
        return "⚙️ <b>Настройки</b>\nСначала выбери сессию.", panel(
            [[button("💬 Сессии", "sessions")]]
        )
    raise ValueError("Unknown menu action")


async def navigate(message, action: str, *, replace: bool = False, reset: bool = False):
    """Only store renderable destinations. Back must never repeat an operation."""
    chat = message.chat.id
    back = action == "back"
    if back:
        if len(panels.trail) < 2:
            action = "home"
        else:
            previous = panels.trail[-2]
            if not previous.route and previous.context != panels.selection(chat):
                # Never reissue a session-specific keyboard for another selection.
                await navigate(message, "current", reset=True)
                return
            if not previous.route:
                await panels.show(
                    message,
                    previous.text,
                    previous.markup.model_copy(deep=True),
                    back=True,
                )
                return
            action = previous.route
    name = action.partition(":")[0]
    target = {
        "project": "sessions",
        "new_session": "home",
        "open_agent": "current",
        "agent": "home",
        "codex": "home",
        "giga_model_set": "home",
        "stop_agent": "tasks",
        "stop_core": "tasks",
    }.get(name, action)
    result = await screen(chat, action)
    await panels.show(
        message, *result, route=target, back=back, replace=replace, reset=reset
    )
