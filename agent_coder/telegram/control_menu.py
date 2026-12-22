"""Common private-chat navigation; executor-specific actions stay in their adapters."""

from __future__ import annotations

from html import escape
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.agent.session import Session, format_stats
from agent_coder.llm.providers import LABELS, executor_for
from agent_coder.telegram import codex_menu, keyboards
from agent_coder.telegram import codex_runtime as rt
from agent_coder.telegram import executor_state as state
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
        and executor_for(session.model)
        == (
            state.get_executor(chat) if state.get_executor(chat) != "codex" else "agent"
        )
        and state.matches_project(chat, session.workspace)
        else None
    )


def projects(catalog: set[Path] | None = None) -> list[Path]:
    paths = _list_projects() if catalog is None else sorted(catalog)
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


async def context(chat: int, catalog: set[Path] | None = None):
    """Restore a pre-upgrade selection from the chosen executor, once."""
    agent = agent_session(chat)
    codex = await codex_menu.active_session(chat, catalog) if rt.available() else None
    project = state.get_project(chat)
    if project is None:
        current = codex if state.get_executor(chat) == "codex" else agent
        if current and Path(current.workspace).is_dir():
            state.set_project(chat, Path(current.workspace))
            project = state.get_project(chat)
            # A pointer retained for the other executor may refer to another project.
            agent = agent_session(chat)
            codex = (
                await codex_menu.active_session(chat, catalog)
                if rt.available()
                else None
            )
    return project, agent, codex


async def screen(chat: int, action: str):
    rt.owner(chat)
    executor = state.get_executor(chat)
    catalog = (
        set(rt.manager().workspaces)
        if executor == "codex" and rt.available()
        else set()
    )
    project, agent, codex = await context(chat, catalog)
    name, _, arg = action.partition(":")
    if name in {"agent", "codex", "claude", "gigachat"}:
        if name != executor:
            if agent_running(chat) or rt.busy(chat):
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
        if path not in projects(catalog if executor == "codex" else None):
            raise ValueError("Project no longer available")
        if agent_running(chat):
            raise ValueError("Agent task active")
        state.set_project(chat, path)
        return await screen(chat, "sessions")

    if name == "new_session":
        if not project or not project.is_dir() or not _workspace_allowed(project)[0]:
            raise ValueError("Select a project first")
        if agent_running(chat):
            raise ValueError("Agent task active")
        if executor == "codex":
            manager = rt.manager()
            if project not in catalog:
                raise ValueError("Workspace not allowed")
            session = await manager.create_session(rt.owner(chat), project)
            state.set_codex_session(chat, session.id)
        else:
            _new_agent_session(chat, project)
        return await screen(chat, "home")

    if name == "open_agent":
        if executor == "codex" or agent_running(chat):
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

    if name == "open_codex":
        if executor != "codex":
            raise ValueError("Codex not selected")
        session = await rt.manager().get_session(rt.owner(chat), arg)
        if (
            not state.matches_project(chat, session.workspace)
            or not rt.manager().session_available(session, catalog)
            or not session.workspace.is_dir()
        ):
            raise ValueError("Session unavailable")
        state.set_project(chat, session.workspace)
        state.set_codex_session(chat, session.id)
        return await screen(chat, "current")

    if name == "home":
        return render_dashboard(
            agent if executor != "codex" else None,
            project=project,
            running=agent_running(chat) if executor != "codex" else rt.busy(chat),
            executor=executor,
            codex_session=codex.id[:10] if codex else None,
            profile=state.pref(chat, "profile", "default"),
            codex_model=(
                await codex_menu.model_label(chat, codex)
                if executor == "codex" and rt.available()
                else "CLI"
            ),
            writing=bool(codex and rt.manager().writing(codex.id)),
            codex_available=state.codex_cli_available(),
            status_detail=(
                "Требуется проверка"
                if executor == "codex"
                and codex
                and codex.status.value == "needs_review"
                else ""
            ),
        ), keyboards.dashboard_keyboard()

    if name == "executors":
        return render_executors(
            agent, executor=executor, codex_available=state.codex_cli_available()
        ), keyboards.executors_keyboard(
            executor, codex_available=state.codex_cli_available()
        )

    if name == "projects":
        paths = projects(catalog if executor == "codex" else None)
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
        text += "\n\nСоздание проекта: /new"
        if executor != "codex":
            text += " · клонирование: /clone"
        return text, panel(rows)

    if name == "sessions":
        items = []
        if executor != "codex":
            for local_session in Session.list_all(chat_id=chat):
                if executor_for(
                    local_session.model
                ) != executor or not state.matches_project(
                    chat, local_session.workspace
                ):
                    continue
                items.append(
                    button(
                        ("✅ " if agent and agent.id == local_session.id else "💬 ")
                        + (local_session.title or local_session.id)[:55],
                        "open_agent:" + local_session.id,
                    )
                )
        elif rt.available():
            for session in await rt.manager().list_sessions(rt.owner(chat)):
                if not rt.manager().session_available(
                    session, catalog
                ) or not state.matches_project(chat, session.workspace):
                    continue
                items.append(
                    button(
                        ("✅ " if codex and codex.id == session.id else "💬 ")
                        + f"{session.workspace.name} · {session.id[:8]} · {session.status.value}",
                        "open_codex:" + session.id,
                    )
                )
        rows, number = page_rows(items, int(arg or 0), "sessions")
        if (
            project
            and project.is_dir()
            and _workspace_allowed(project)[0]
            and (executor != "codex" or (rt.available() and project in catalog))
        ):
            rows.insert(0, [button("＋ Новая сессия", "new_session")])
        rows.append([button("📂 Выбрать проект", "projects")])
        engine = LABELS[executor]
        scope = escape(project.name) if project else "Все проекты"
        return (
            f"💬 <b>Сессии · {engine}</b> · {number}\n📂 {scope}"
            + ("\nСессий пока нет." if not items else ""),
            panel(rows),
        )

    if name == "help":
        return (
            "❓ <b>Справка</b>\n\nПроект → сессия → задача.\n"
            "Исполнитель выбирается вручную. Истории независимы.\n"
            "Codex: текстовые задачи, лимиты и подтверждения в Telegram.\n\n"
            + render_help_text(),
            panel([]),
        )

    if name == "tasks":
        rows = []
        text = "📋 <b>Задачи</b>"
        if agent_running(chat):
            text += "\nAgent Coder · выполняется"
            rows.append([button("⏹ Остановить Agent Coder", "stop_agent")])
        if rt.available():
            for (owner, sid), tid in list(rt._active.items()):
                if owner == chat:
                    rows.append([button(f"⏹ Codex · {sid[:8]}", "stop:" + tid)])
        if not rows:
            text += "\n" + (
                "Codex · запуск/завершение" if rt.busy(chat) else "Нет активных задач"
            )
        rows.append([button("🔄 Обновить", "tasks")])
        return text, panel(rows)

    if name == "stop_agent":
        task = _running.get(chat)
        if task and not task.done() and not task.cancelling():
            task.cancel()
        return await screen(chat, "tasks")
    if name == "stop":
        await rt.cancel(chat, arg)
        return await screen(chat, "tasks")

    if name == "current":
        engine = LABELS[executor]
        text = f"💬 <b>Текущая сессия · {engine}</b>\n"
        if project:
            text += f"📂 <code>{escape(str(project))}</code>\n"
        rows = [[button("💬 Сессии", "sessions"), button("📋 Задачи", "tasks")]]
        if executor != "codex" and agent:
            reasoning, verbosity, tier = agent.effective_model_settings()
            usage = agent.total_usage
            text += (
                f"{_session_summary(agent)}\nМодель: <code>{escape(agent.model)}</code>\n"
                f"Reasoning: {escape(reasoning or '—')} · Verbosity: {escape(verbosity or '—')} · Tier: {escape(tier or '—')}\n"
                f"YOLO: {'вкл' if agent.yolo else 'выкл'} · {'Выполняется' if agent_running(chat) else 'Нет активной задачи'}\n"
                f"Запросов: {agent.request_count} · Токены: {usage.input_tokens} вход / {usage.output_tokens} выход"
            )
            if agent.task_state.get("id"):
                text += f"\nЗадача: <code>{escape(str(agent.task_state['id']))}</code>"
            return text, keyboards.session_menu_keyboard(agent)
        if executor == "codex" and codex:
            profile = state.pref(chat, "profile", "default")
            model = await codex_menu.model_label(chat, codex)
            text += (
                f"ID: <code>{escape(codex.id)}</code> · {escape(codex.status.value)}\n"
                f"Профиль: {escape(profile)} · Модель: {escape(model)}\n"
                f"Доступ: {'Workspace-write' if rt.manager().writing(codex.id) else 'Read-only'}"
            )
            if codex.last_task_id:
                text += f"\nПоследняя задача: <code>{escape(codex.last_task_id)}</code>"
                try:
                    last_task = await rt.manager().get_task(
                        rt.owner(chat), codex.last_task_id
                    )
                    text += " · " + escape(last_task.status.value)
                except Exception:
                    text += " · статус недоступен"
            rows.insert(0, [button("⚙️ Настройки", "settings")])
        else:
            text += (
                "Codex недоступен."
                if executor == "codex" and not rt.available()
                else "Нет активной сессии."
            )
        return text, panel(rows)

    if executor == "codex":
        if not rt.available():
            return "Codex недоступен. Переключи исполнитель вручную.", panel([])
        return await codex_menu.screen(chat, action)
    if name == "stats":
        return (
            "📊 <b>Ресурсы · Agent Coder</b>\n"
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
                f"⚙️ <b>Настройки · Agent Coder</b>\n"
                f"💬 {escape(agent.title or agent.id)}",
                keyboards.session_menu_keyboard(agent),
            )
        return "⚙️ <b>Настройки</b>\nСначала выбери сессию.", panel(
            [[button("💬 Сессии", "sessions")]]
        )
    if name == "git":
        return (
            "🔀 <b>Git · Agent Coder</b>\n"
            + (f"📂 {escape(project.name)}" if project else "Сначала выбери проект.")
            + (
                "\n\n/worktree имя ветка"
                "\n/push"
                "\n/bootstrap"
                "\n/test preflight|pytest|ruff"
                "\n/integrate копия имя-review"
                if agent
                else ""
            ),
            panel(
                [
                    [
                        button("Git status", "agent_git:status"),
                        button("Git diff", "agent_git:diff"),
                    ]
                ]
                if agent
                else [[button("💬 Сессии", "sessions")]]
            ),
        )
    raise ValueError("Unknown menu action")


async def navigate(message, action: str, *, replace: bool = False, reset: bool = False):
    """Only store renderable destinations. Back must never repeat an operation."""
    chat = message.chat.id
    back = action == "back"
    if back:
        if len(codex_menu.trail) < 2:
            action = "home"
        else:
            previous = codex_menu.trail[-2]
            if not previous.route and previous.context != codex_menu.selection(chat):
                # Never reissue a session-specific keyboard for another selection.
                await navigate(message, "current", reset=True)
                return
            if not previous.route:
                await codex_menu.show(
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
        "open_codex": "current",
        "agent": "home",
        "codex": "home",
        "stop": "tasks",
        "stop_agent": "tasks",
        "model": "settings",
        "profile": "settings",
        "write": "settings",
        "readonly": "settings",
        "review": "settings",
    }.get(name, action)
    result = await screen(chat, action)
    await codex_menu.show(
        message, *result, route=target, back=back, replace=replace, reset=reset
    )
