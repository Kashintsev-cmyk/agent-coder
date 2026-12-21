"""Простые команды и callbacks UI: /start, /help, /projects, /sessions,
/current, /cost, /mode, /cancel, /new, /delete, /history, /model, /reasoning,
/balance.

Задачи и approval — в task.py / approval.py.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from aiogram import Bot, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from agent_coder.agent.session import Session, content_to_text, format_stats
from agent_coder.config import config
from agent_coder.llm.client import LLMClient
from agent_coder.llm.types import format_cost
from agent_coder.telegram import (
    codex_menu,
    codex_runtime,
    control_menu,
    executor_state,
    keyboards,
)
from agent_coder.telegram import state as tg_state
from agent_coder.telegram.commands_registry import render_help_text
from agent_coder.telegram.renderer import html_escape

from .project_utils import (
    _PROJECTS_DEFAULT_DIR,
    _create_project_on_disk,
    _create_session,
    _parse_project,
    _unpack_project,
    _validate_project_name,
    _workspace_allowed,
)
from .shared import (
    _fmt_cost,
    _get_active_session,
    _list_projects,
    _running,
    _session_summary,
    panel_callbacks,
    require_agent,
    router,
)

logger = logging.getLogger(__name__)


# ---------- /start, /help ----------


def _apply_recommended_model(session) -> None:
    """При смене режима — рекомендованная модель, если не выбран вручную.

    Фикс бага 2026-10-19: смена режима меняла только session.mode,
    session.model оставался от прошлого режима (UI показывал deepseek,
    роутер при запуске подменял на kimi → рассинхрон UI и истории).
    Ручной выбор (model_manual=True) не перекрываем — это выбор пользователя.
    """
    if (
        executor_state.codex_enabled()
        or session.model_manual
        or not config.MODEL_ROUTER_ENABLED
    ):
        return
    recommended = config.RECOMMENDED_MODEL_ID
    if recommended:
        session.set_model(recommended, user_selected=False)


def _private_control(message: Message) -> bool:
    return message.chat.id == config.TELEGRAM_USER_ID and message.chat.type == "private"


async def _open_control(message: Message, action: str) -> bool:
    if not _private_control(message):
        return False
    async with codex_menu.lock:
        await codex_menu.show(
            message,
            *await control_menu.screen(message.chat.id, action),
            reopen=True,
            route=action,
        )
    return True


@router.message(Command("bootstrap"))
async def cmd_bootstrap(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "bootstrap")


@router.message(Command("worktree"))
async def cmd_worktree(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "worktree")


@router.message(Command("stage"))
async def cmd_stage(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "stage")


@router.message(Command("commit"))
async def cmd_commit(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "commit")


@router.message(Command("isolate"))
async def cmd_isolate(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "isolate")


@router.message(Command("integrate"))
async def cmd_integrate(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "integrate")


@router.message(Command("autonomy"))
async def cmd_autonomy(message: Message) -> None:
    from agent_coder.telegram.git_operations import autonomy_status

    await autonomy_status(message)


@router.message(Command("test"))
async def cmd_isolated_test(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "test")


@router.message(Command("push"))
async def cmd_push(message: Message) -> None:
    from agent_coder.telegram.git_operations import prompt_operation

    await prompt_operation(message, "push")


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await _open_control(message, "home")


@router.callback_query(F.data.startswith("ui:"))
async def cb_dashboard(query: CallbackQuery) -> None:
    message = query.message
    if (
        not isinstance(message, Message)
        or not _private_control(message)
        or query.from_user.id != message.chat.id
    ):
        await query.answer("Открой личный чат с ботом", show_alert=True)
        return
    async with codex_menu.lock:
        chat = message.chat.id
        raw = query.data or ""
        action = codex_menu.consume(chat, message.message_id, raw)
        if not action:
            await query.answer("Меню устарело · /start")
            return
        original = action
        frame = codex_menu.trail[-1]
        try:
            if action.startswith("panel:"):
                data = action.removeprefix("panel:")
                if (
                    not data.startswith(("srv", "mig:", "pc:yes:"))
                    and data != "pc:no"
                    and executor_state.get_executor(chat) == "codex"
                ):
                    raise ValueError("Agent not selected")
                await panel_callbacks.trigger(
                    query.model_copy(update={"data": data}), bot=message.bot
                )
                if codex_menu.trail[-1] is frame and codex_menu.retryable(action):
                    codex_menu.actions[raw] = action
                return
            if action.startswith("gitop:"):
                from agent_coder.telegram.git_operations import confirm_operation

                action = (await confirm_operation(message, action)) or "git"
            elif action.startswith(("git:", "diff:")):
                if executor_state.get_executor(chat) != "codex":
                    raise ValueError("Codex not selected")
                await codex_menu.export_git(message, action)
                action = "git"
            elif action.startswith("agent_git:"):
                if executor_state.get_executor(chat) == "codex":
                    raise ValueError("Agent not selected")
                session = control_menu.agent_session(chat)
                if not session:
                    raise ValueError("No selected session")
                from agent_coder.codex.changes import inspect_git
                from agent_coder.telegram.codex_monitor import redact
                from agent_coder.workspace_lock import acquire

                kind = action.split(":", 1)[1]
                if kind not in {"status", "diff"}:
                    raise ValueError("Unknown git action")
                workspace = Path(session.workspace).resolve(strict=True)
                if not _workspace_allowed(workspace)[0]:
                    raise ValueError("Workspace not allowed")
                lease = await acquire(workspace)
                try:
                    content = redact(
                        await inspect_git(workspace, lease, diff=kind == "diff")
                    )
                finally:
                    lease.release()
                from aiogram.types import BufferedInputFile

                if len(content) > 3000:
                    await message.answer_document(
                        BufferedInputFile(
                            content.encode(),
                            filename="changes.diff" if kind == "diff" else "status.txt",
                        )
                    )
                else:
                    await message.answer(content or "Нет изменений.", parse_mode=None)
                action = "git"
            await control_menu.navigate(message, action)
        except Exception:
            logger.warning("Dashboard action failed")
            # Leave sibling navigation active even if Telegram cannot redraw.
            if codex_menu.trail[-1] is frame and codex_menu.retryable(original):
                codex_menu.actions[raw] = original
            await query.answer(
                "Недоступно или состояние изменилось · /start", show_alert=True
            )
            return
        await query.answer()


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    if await _open_control(message, "help"):
        return
    await message.answer(render_help_text(), parse_mode="HTML")


# ---------- /projects ----------


@router.message(Command("projects"))
async def cmd_projects(message: Message) -> None:
    if await _open_control(message, "projects"):
        return
    projects = _list_projects()
    if not projects:
        await message.answer("Не нашёл проектов в настроенных папках.")
        return
    await message.answer(
        "📂 <b>Проекты:</b>\n\nВыбери проект:",
        reply_markup=keyboards.projects_keyboard(projects),
        parse_mode="HTML",
    )


# ---------- /new ----------


async def _fork_session(message: Message, source_id: str, *, edit=False) -> None:
    chat_id = message.chat.id
    if executor_state.get_executor(chat_id) == "codex":
        await message.answer("Для продолжения Agent Coder выбери его в меню.")
        return
    running = _running.get(chat_id)
    if running and not running.done():
        await message.answer(
            "Дождись завершения текущего запуска или используй /cancel."
        )
        return
    from agent_coder.llm.providers import executor_for

    source = Session.load(source_id)
    if (
        source is None
        or source.chat_id != chat_id
        or executor_for(source.model) != executor_state.get_executor(chat_id)
    ):
        await message.answer("Сессия другого исполнителя недоступна.")
        return
    session = Session.fork(
        source_id,
        chat_id=chat_id,
        workspace_allowed=lambda path: _workspace_allowed(path)[0],
    )
    if session is None:
        await message.answer("Исходная сессия или её workspace недоступны.")
        return
    executor_state.set_project(chat_id, Path(session.workspace))
    tg_state.set_active_session(chat_id, session.id)
    if edit:
        await control_menu.navigate(message, "home")
        return
    if await _open_control(message, "home"):
        return
    await message.answer(
        f"✅ Продолжение в новой сессии:\n{_session_summary(session)}",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )


@router.message(Command("fork"))
async def cmd_fork(message: Message) -> None:
    if not await require_agent(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    source_id = parts[1].strip() if len(parts) == 2 else None
    if not source_id and (active := _get_active_session(message.chat.id)):
        source_id = active.id
    if not source_id:
        await message.answer("Нет активной сессии. Укажи /fork <ID>.")
        return
    await _fork_session(message, source_id)


@panel_callbacks(F.data.startswith("fork:"))
async def cb_fork(query: CallbackQuery) -> None:
    await query.answer()
    if isinstance(query.message, Message) and query.data is not None:
        await _fork_session(query.message, query.data.removeprefix("fork:"), edit=True)


@router.message(Command("new"))
async def cmd_new(message: Message) -> None:
    """Создать или открыть проект.

    Формат:
      /new <name>     → ~/bots/<name> (создаст, если нет)
      /new /abs/path  → открыть существующий по пути
    """
    if (
        executor_state.get_executor(message.chat.id) == "codex"
        and not codex_runtime.available()
    ):
        await message.answer("Codex недоступен. Переключи исполнитель вручную.")
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Укажи имя проекта: <code>/new weather-bot</code>\n\n"
            f"Проект создастся в <code>{_PROJECTS_DEFAULT_DIR}/</code>\n"
            "Стандарт: scaffold (pyproject · AGENTS.md · CI · tests · git init).\n\n"
            "Или полный путь, если проект уже есть:\n"
            "<code>/new /home/botuser/projects/existing</code>",
            parse_mode="HTML",
        )
        return

    arg = parts[1].strip()

    if arg.startswith(("/", "./", "../")):
        path = Path(arg).resolve()
        if not path.is_dir():
            await message.answer(
                f"❌ Директория не найдена: <code>{html_escape(str(path))}</code>\n"
                f"По явным путям проект не создаётся. Используй короткое имя:\n"
                f"<code>/new my-project</code>",
                parse_mode="HTML",
            )
            return
        ok, reason = _workspace_allowed(path)
        if not ok:
            await message.answer(
                f"❌ Путь <code>{html_escape(str(path))}</code> не разрешён: {reason}",
                parse_mode="HTML",
            )
            return
        await _create_session(message.chat.id, message, str(path))
        return

    try:
        arg, callback = _parse_project(arg)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    target = (_PROJECTS_DEFAULT_DIR / arg).resolve()
    if target.is_dir():
        await _create_session(message.chat.id, message, str(target))
        return

    await codex_menu.open_panel(
        message,
        f"📁 Проекта <b>{html_escape(parts[1])}</b> ещё нет.\n"
        f"Создать <code>{html_escape(str(target))}</code>?\n\n"
        f"<i>Будет создан: pyproject.toml · AGENTS.md · CI · tests · git init.</i>",
        reply_markup=keyboards.confirm_create_project_keyboard(callback),
        parse_mode="HTML",
    )


# ---------- /sessions ----------


@router.message(Command("sessions"))
async def cmd_sessions(message: Message) -> None:
    if await _open_control(message, "sessions"):
        return
    sessions = Session.list_all(chat_id=message.chat.id)
    if not sessions:
        await message.answer("Сессий пока нет. /projects — выбрать проект.")
        return
    await message.answer(
        "📚 <b>Последние сессии:</b>\n\nВыбери:",
        reply_markup=keyboards.sessions_keyboard(sessions),
        parse_mode="HTML",
    )


# ---------- /current, /cost, /mode ----------


@router.message(Command("current"))
async def cmd_current(message: Message) -> None:
    if await _open_control(message, "current"):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии. /projects — выбрать проект.")
        return
    await message.answer(
        f"Текущая сессия:\n{_session_summary(session)}",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )


@router.message(Command("cost"))
async def cmd_cost(message: Message) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    u = session.total_usage
    await message.answer(
        f"💰 <b>Сессия {session.id}</b>\n"
        f"Запросов: {session.request_count}\n"
        f"Tokens in: {u.input_tokens} (cache {u.cache_read_tokens})\n"
        f"Tokens out: {u.output_tokens}\n"
        f"Стоимость: <b>{_fmt_cost(u.cost)}</b>",
        parse_mode="HTML",
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    """Агрегаты сессии: токены, стоимость и статистика по инструментам."""
    if await _open_control(message, "stats"):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    await message.answer(
        f"📊 <b>Статистика</b>\n<pre>{html_escape(format_stats(session))}</pre>",
        parse_mode="HTML",
    )


@router.message(Command("mode"))
async def cmd_mode(message: Message) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    parts = (message.text or "").split(maxsplit=1)
    requested_mode = parts[1].strip() if len(parts) >= 2 else ""
    if requested_mode not in {"plan", "act"}:
        await message.answer(
            "Агент определяет характер работы по вашему запросу.",
            parse_mode="HTML",
        )
        return
    # /mode act принимается только для совместимости со старыми клиентами.
    await message.answer(
        "Переключение режимов больше не требуется.",
        parse_mode="HTML",
    )


# ---------- /cancel ----------


@router.message(Command("yolo"))
async def cmd_yolo(message: Message) -> None:
    """Переключить режим без подтверждений (per-session).

    /yolo         — toggle
    /yolo on|off  — явно
    """
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии. /projects — выбрать проект.")
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) >= 2:
        val = parts[1].strip().lower()
        if val not in ("on", "off"):
            await message.answer(
                "Использование: <code>/yolo</code> (toggle) или "
                "<code>/yolo on|off</code>",
                parse_mode="HTML",
            )
            return
        session.yolo = val == "on"
    else:
        session.yolo = not session.yolo

    session.save()

    if session.yolo:
        await codex_menu.open_panel(
            message,
            "⚡ <b>YOLO включён</b>\n\n"
            "Опасные операции (run_command с rm/kill/sudo/...) больше не "
            "запрашивают подтверждение. Работает только в этой сессии.\n\n"
            "Отключить: <code>/yolo off</code>",
            reply_markup=keyboards.session_menu_keyboard(session),
            parse_mode="HTML",
        )
    else:
        await codex_menu.open_panel(
            message,
            "🔒 <b>YOLO выключен</b>\n\n"
            "Опасные операции снова запрашивают подтверждение.",
            reply_markup=keyboards.session_menu_keyboard(session),
            parse_mode="HTML",
        )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    if executor_state.get_executor(message.chat.id) == "codex":
        target = (message.text or "").partition(" ")[2].strip()
        ok = await codex_runtime.cancel(message.chat.id, target)
        if ok:
            text = "Остановка запрошена"
        elif codex_runtime.busy(message.chat.id):
            text = "Выбери задачу в /start → Задачи"
        else:
            text = "Нечего отменять."
        await message.answer(text)
        return
    task = _running.get(message.chat.id)
    if task and not task.done():
        if task.cancelling():
            await message.answer("⏳ Остановка уже запрошена.")
            return
        task.cancel()
        await message.answer("⏹ Остановка запрошена.")
    else:
        await message.answer("Нечего отменять.")


# ---------- Callback: выбор проекта / сессии / режима ----------


@panel_callbacks(F.data.startswith("pc:yes:"))
async def cb_project_create_yes(query: CallbackQuery, bot: Bot) -> None:
    """Подтверждение создания проекта."""
    chat_id = query.message.chat.id
    is_codex = executor_state.get_executor(chat_id) == "codex"

    if is_codex and (
        query.message.chat.type != "private"
        or chat_id != config.TELEGRAM_USER_ID
        or query.from_user.id != chat_id
        or not codex_runtime.available()
    ):
        await query.answer("Codex недоступен", show_alert=True)
        return

    if control_menu.agent_running(chat_id) or codex_runtime.busy(chat_id):
        await query.answer("Сначала заверши текущую задачу", show_alert=True)
        return

    try:
        name, profile = _unpack_project(query.data.split(":", 2)[2])
    except ValueError:
        await query.answer("Неверный профиль", show_alert=True)
        return
    err = _validate_project_name(name)
    if err:
        await query.answer(f"Некорректное имя: {err}", show_alert=True)
        return

    await codex_menu.edit_panel(
        query.message,
        f"⏺ Создаю <b>{html_escape(name)}</b>…",
        replace=True,
    )
    try:
        path = await _create_project_on_disk(name, profile)
    except Exception as e:
        logger.exception("create project failed")
        await codex_menu.edit_panel(
            query.message,
            f"❌ Не удалось создать: <code>{html_escape(str(e))}</code>",
            replace=True,
        )
        await query.answer("Ошибка")
        return

    if is_codex:
        await query.answer("Проект создан")
        await _create_session(chat_id, query.message, str(path), edit=True)
        return

    # Если GITHUB_TOKEN настроен — предложить создать репо на GitHub
    if config.GITHUB_TOKEN:
        await codex_menu.edit_panel(
            query.message,
            f"✅ Проект создан: <code>{html_escape(str(path))}</code>\n"
            f"<i>git init · для установки см. README (uv lock и uv sync)</i>\n\n"
            f"🐙 Выполнить uv lock, первый commit и push на GitHub?",
            reply_markup=keyboards.gh_offer_keyboard(name),
            replace=True,
        )
        await query.answer("Проект создан")
        return

    await codex_menu.edit_panel(
        query.message,
        f"✅ Проект создан: <code>{html_escape(str(path))}</code>\n"
        f"<i>git init · для установки см. README (uv lock и uv sync)</i>",
        replace=True,
    )
    await query.answer("Проект создан")
    await _create_session(query.message.chat.id, query.message, str(path), edit=True)


@panel_callbacks(F.data == "yolo_toggle")
async def cb_yolo_toggle(query: CallbackQuery) -> None:
    """Toggle YOLO-режима из меню сессии."""
    session = _get_active_session(query.message.chat.id)
    if session is None:
        await query.answer("Нет сессии", show_alert=True)
        return
    session.yolo = not session.yolo
    session.save()
    await control_menu.navigate(query.message, "current", replace=True)
    await query.answer("YOLO: " + ("вкл ⚡" if session.yolo else "выкл 🔒"))


@panel_callbacks(F.data == "pc:no")
async def cb_project_create_no(query: CallbackQuery) -> None:
    await codex_menu.edit_panel(query.message, "❌ Создание отменено.", replace=True)
    await query.answer()


@router.callback_query(F.data.startswith("mode:"))
async def cb_mode(query: CallbackQuery) -> None:
    """Compatibility for the Plan hint on pending tasks."""
    await query.answer("Единый рабочий режим. Текущая сессия · /current")


@panel_callbacks(F.data.startswith("cost:"))
async def cb_cost(query: CallbackQuery) -> None:
    sid = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if session is None or session.id != sid:
        await query.answer("Сессия не найдена", show_alert=True)
        return
    u = session.total_usage
    await query.answer(
        f"{_fmt_cost(u.cost)} · {session.request_count} запр.",
        show_alert=True,
    )


# ---------- Команды /model и /reasoning ----------


@router.message(Command("reasoning"))
async def cmd_reasoning(message: Message) -> None:
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if not session:
        await message.answer("Нет активной сессии.")
        return
    from agent_coder.model_catalog import catalog

    m = catalog.get(session.model)
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for(session.model, bool(m and m.reasoning_effort))
    if not levels:
        name = m.name if m else session.model
        await message.answer(
            f"Модель {name} не поддерживает настройку уровня reasoning."
        )
        return
    note = (
        "\n\n<i>none проверен на отдельных маршрутах RouterAI; "
        "другой endpoint может его игнорировать.</i>"
        if "none" in levels
        else ""
    )
    text = f"💭 <b>Reasoning</b>\n\nТекущий: <b>{session.reasoning_effort}</b>{note}"
    markup = keyboards.reasoning_keyboard(session.reasoning_effort, levels=levels)
    await codex_menu.open_panel(message, text, reply_markup=markup)


@router.message(Command("balance"))
async def cmd_balance(message: Message) -> None:
    """Показать баланс routerai."""
    if not await require_agent(message):
        return

    client = LLMClient()
    await client.start()
    try:
        data = await client.get_balance()
    except Exception as e:
        await message.answer(
            f"❌ Не удалось получить баланс: <code>{html_escape(str(e))}</code>",
            parse_mode="HTML",
        )
        return
    finally:
        await client.close()

    # RouterAI отдаёт: {"data": {"credits": <float>}}
    # Разбираем любую структуру — плоскую или вложенную
    credits: float | None = None

    def _find_credits(obj) -> float | None:
        if isinstance(obj, dict):
            for key in ("credits", "balance", "credit"):
                v = obj.get(key)
                if isinstance(v, (int, float)):
                    return float(v)
            for v in obj.values():
                found = _find_credits(v)
                if found is not None:
                    return found
        return None

    credits = _find_credits(data)

    if credits is None:
        await message.answer(
            f"⚠️ Не удалось разобрать баланс.\n"
            f"Ответ API:\n<pre>{html_escape(str(data)[:500])}</pre>",
            parse_mode="HTML",
        )
        return

    lines = [
        "💳 <b>Баланс RouterAI</b>",
        "",
        f"<b>{format_cost(credits)}</b>",
    ]

    # Активная сессия — сколько уже потрачено в ней
    session = _get_active_session(message.chat.id)
    if session and session.total_usage.cost > 0:
        lines.append("")
        lines.append(
            f"<blockquote>📊 Текущая сессия <code>{session.id}</code>\n"
            f"Потрачено: <b>{format_cost(session.total_usage.cost)}</b></blockquote>"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


# ---------- /delete ----------


@router.message(Command("delete"))
async def cmd_delete(message: Message) -> None:
    if not await require_agent(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    sid = parts[1].strip() if len(parts) > 1 else None
    if not sid:
        active = _get_active_session(message.chat.id)
        sid = active.id if active else None
        if not sid:
            await message.answer("Нет активной сессии.")
            return

    session = Session.load(sid)
    if (
        session is None
        or session.chat_id != message.chat.id
        or not executor_state.matches_project(message.chat.id, session.workspace)
    ):
        await message.answer(
            f"Сессия не найдена: <code>{html_escape(sid)}</code>",
            parse_mode="HTML",
        )
        return

    await codex_menu.open_panel(
        message,
        f"🗑 <b>Удалить сессию?</b>\n\n"
        f"ID: <code>{session.id}</code>\n"
        f"Заголовок: <b>{html_escape(session.title)}</b>\n"
        f"Запросов: {session.request_count}\n"
        f"Стоимость: {_fmt_cost(session.total_usage.cost)}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Удалить", callback_data=f"del:{session.id}"
                    ),
                    InlineKeyboardButton(text="❌ Отмена", callback_data="del_cancel"),
                ]
            ]
        ),
        parse_mode="HTML",
    )


@panel_callbacks(F.data.startswith("del:"))
async def cb_delete_confirm(query: CallbackQuery) -> None:
    message = query.message
    sid = query.data.split(":", 1)[1]
    session = Session.load(sid)
    if (
        session is None
        or session.chat_id != message.chat.id
        or not executor_state.matches_project(message.chat.id, session.workspace)
    ):
        await codex_menu.edit_panel(
            message, "Сессия уже удалена или не найдена.", replace=True
        )
        await query.answer()
        return

    from agent_coder.agent.runtime import agent_owner
    from agent_coder.tasks.journal import TaskConflict, TaskJournal

    journal = TaskJournal()
    identity = agent_owner(message.chat.id)
    try:
        fd = journal.agent_session_lock(identity, session.id)
    except TaskConflict:
        await query.answer("Сначала заверши задачу в этой сессии.", show_alert=True)
        return
    try:
        await journal.interrupt_active(identity, "agent", session_id=session.id)
        session.delete()
    finally:
        os.close(fd)
    active_id = tg_state.get_active_session(query.message.chat.id)
    if active_id == sid:
        tg_state.clear_active_session(query.message.chat.id)

    await control_menu.navigate(message, "sessions", reset=True)
    await query.answer("🗑 Удалено")


@panel_callbacks(F.data == "del_cancel")
async def cb_delete_cancel(query: CallbackQuery) -> None:
    await control_menu.navigate(query.message, "back")
    await query.answer()


# ---------- История сессии ----------


@panel_callbacks(F.data.startswith("history:"))
async def cb_history(query: CallbackQuery) -> None:

    sid = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if session is None or session.id != sid:
        await query.answer("Сессия не найдена", show_alert=True)
        return

    await _send_history_preview(query, session)


@router.message(Command("history"))
async def cmd_history(message: Message) -> None:
    """Показать историю активной сессии."""
    if not await require_agent(message):
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Нет активной сессии.")
        return
    await _send_history_preview(message, session)


async def _send_history_preview(source, session: Session) -> None:
    """Компактный вывод последних N сообщений + кнопка экспорта."""
    import html as _html

    def esc(s: str) -> str:
        return _html.escape(s, quote=False)

    # Последние 10 пар (user + assistant)
    messages = session.messages
    # Отфильтруем служебные (tool, system)
    pairs = []
    last_user = None
    for msg in messages:
        role = msg.get("role")
        content = content_to_text(msg.get("content")).strip()
        if role == "system":
            continue
        if role == "user":
            last_user = content
        elif role == "assistant" and content:
            pairs.append((last_user or "(без запроса)", content))
            last_user = None

    if not pairs:
        text = f"📜 <b>История</b> · сессия <code>{session.id}</code>\n\n(пусто)"
    else:
        recent = pairs[-5:]
        lines = [
            f"📜 <b>История</b> · <code>{session.id}</code>",
            f"<i>Всего пар: {len(pairs)} · показаны последние {len(recent)}</i>",
            "",
        ]
        for user_msg, assistant_msg in recent:
            u = esc(user_msg[:120]) + ("…" if len(user_msg) > 120 else "")
            a = esc(assistant_msg[:200]) + ("…" if len(assistant_msg) > 200 else "")
            lines.append(f"👤 {u}")
            lines.append(f"🤖 {a}")
            lines.append("")
        text = "\n".join(lines)

    # Dialog history remains separate from the journal of execution runs.
    from agent_coder.agent.runtime import agent_owner
    from agent_coder.tasks.journal import TaskJournal

    if session.chat_id:
        journal = TaskJournal()
        identity = agent_owner(session.chat_id)
        try:
            await journal.agent_active(identity, session.id)
            runs = await journal.recent_for_session(
                identity, session.id, executor="agent", limit=3
            )
            if runs:
                labels = {
                    "queued": "в очереди",
                    "running": "в работе",
                    "waiting_approval": "ожидает подтверждения",
                    "complete": "завершена",
                    "error": "ошибка",
                    "cancelled": "отменена",
                    "stopped": "остановлена",
                    "interrupted": "прервана",
                }
                text += "\n<b>Последние задачи</b>\n" + "\n".join(
                    f"• {labels.get(run['status'], run['status'])}: {esc(run['prompt'][:100])}"
                    for run in runs
                )
        except (OSError, RuntimeError):
            logger.warning("Agent task history unavailable", exc_info=True)

    # Кнопки: экспорт + назад
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📥 Скачать полную (.md)",
                    callback_data=f"hist_md:{session.id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data="ui:back",
                )
            ],
        ]
    )

    if hasattr(source, "message"):  # callback
        await codex_menu.edit_panel(source.message, text, reply_markup=kb)
        await source.answer()
    else:  # message
        await codex_menu.open_panel(source, text, reply_markup=kb)


@panel_callbacks(F.data.startswith("hist_md:"))
async def cb_history_md(query: CallbackQuery) -> None:
    """Отправить полную историю как .md файл."""
    import time as _time

    from aiogram.types import FSInputFile

    sid = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if session is None or session.id != sid:
        await query.answer("Сессия не найдена", show_alert=True)
        return

    # Собираем markdown
    lines = [
        f"# История сессии {session.id}",
        "",
        f"- **Проект:** `{session.workspace}`",
        f"- **Модель:** `{session.model}`",
        f"- **Reasoning:** `{session.reasoning_effort}`",
        f"- **Запросов:** {session.request_count}",
        f"- **Стоимость:** {session.total_usage.cost:.4f} ₽",
        f"- **Создана:** {_time.strftime('%Y-%m-%d %H:%M', _time.localtime(session.created_at))}",
        "",
        "---",
        "",
    ]
    for msg in session.messages:
        role = msg.get("role")
        content = content_to_text(msg.get("content")).strip()
        if not content:
            continue
        if role == "user":
            lines.append(f"## 👤 Пользователь\n\n{content}\n")
        elif role == "assistant":
            lines.append(f"## 🤖 Ассистент\n\n{content}\n")
        elif role == "tool":
            # Первые 200 символов каждого tool-результата
            brief = content[:200] + ("…" if len(content) > 200 else "")
            lines.append(
                f"<details><summary>🔧 tool</summary>\n\n```\n{brief}\n```\n</details>\n"
            )
        elif role == "system":
            # Пропускаем (это огромный промпт)
            continue

    md_text = "\n".join(lines)

    # Сохраняем в sessions/history/
    hist_dir = config.SESSIONS_DIR / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    ts = _time.strftime("%Y%m%d_%H%M%S")
    md_path = hist_dir / f"{session.id}_{ts}.md"
    md_path.write_text(md_text, encoding="utf-8")

    await query.message.answer_document(
        FSInputFile(str(md_path)),
        caption=f"📜 История сессии {session.id} · {len(md_text)} символов",
    )
    await query.answer("📥 Отправлено")


@router.message(Command("model"))
async def cmd_model(message: Message) -> None:
    """Показать меню выбора модели."""
    if executor_state.get_executor(message.chat.id) == "codex":
        await _open_control(message, "models")
        return
    session = _get_active_session(message.chat.id)
    if not session:
        await message.answer("Нет активной сессии. /projects — выбрать проект.")
        return
    from agent_coder.models import get_model_name

    text = (
        f"🧠 <b>Модель</b>\n\n"
        f"Текущая: <b>{get_model_name(session.model)}</b>\n"
        f"<code>{session.model}</code>"
    )
    markup = keyboards.models_keyboard(session.model)
    await codex_menu.open_panel(message, text, reply_markup=markup)
