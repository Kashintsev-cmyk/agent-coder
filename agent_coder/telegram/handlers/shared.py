"""Общие утилиты и единый Router для всех Telegram-хендлеров.

Здесь:
- единый Router (фильтр по TELEGRAM_USER_ID)
- утилиты без глобального состояния: _list_projects, _fmt_cost,
  _session_summary, _get_active_session

Глобальное состояние (_running, _pending, _shutting_down, shutdown)
живёт здесь, чтобы быть доступным всем подмодулям (task.py, commands.py).
"""

from __future__ import annotations

import asyncio
import logging
from html import escape
from pathlib import Path

from aiogram import Bot, F, Router

from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.telegram import executor_state
from agent_coder.telegram import state as tg_state

logger = logging.getLogger(__name__)

# ---------- Глобальное состояние задач ----------
# Активные задачи: {chat_id: asyncio.Task}
_running: dict[int, asyncio.Task] = {}
# Ожидания approval: {request_id: asyncio.Future}
_pending: dict[str, asyncio.Future] = {}
# Идёт ли корректная остановка (меняет тексты уведомлений)
_shutting_down = False


async def shutdown(bot: Bot) -> None:
    """Корректная остановка: уведомить и прервать активные задачи.

    Вызывается при получении SIGTERM/SIGINT перед выходом процесса.
    """
    global _shutting_down
    _shutting_down = True

    # Висящие подтверждения сразу отклоняем, чтобы циклы не ждали таймаут
    for request_id, future in list(_pending.items()):
        _pending.pop(request_id, None)
        if not future.done():
            future.set_result(False)

    active = [(cid, t) for cid, t in _running.items() if not t.done()]
    if not active:
        return

    for cid, _ in active:
        try:
            await bot.send_message(cid, "🔄 Бот перезагружается, задача прервана.")
        except Exception as e:
            logger.warning("shutdown notify failed: %s", e)

    for _, task in active:
        task.cancel()
    await asyncio.gather(*(t for _, t in active), return_exceptions=True)


# Единый роутер — регистрируется в handlers/__init__.py.
# Все подмодули вешают свои хендлеры через @router.message / @router.callback_query
router = Router()
# Only dispatched after verification of the private panel capability.
panel_callbacks = Router().callback_query


async def require_agent(message) -> bool:
    if executor_state.get_executor(message.chat.id) != "codex":
        return True
    await message.answer(
        "Команда доступна в Agent Coder. Выбери исполнителя вручную в /start."
    )
    return False


# Ограничиваем доступ одним пользователем
router.message.filter(F.from_user.id == config.TELEGRAM_USER_ID)
router.callback_query.filter(F.from_user.id == config.TELEGRAM_USER_ID)


def _list_projects() -> list[Path]:
    """Canonical direct children. A broken entry must not hide its siblings."""
    projects: set[Path] = set()
    for root in config.TELEGRAM_PROJECTS_DIRS:
        try:
            base = root.resolve(strict=True)
            for child in base.iterdir():
                if child.name.startswith("."):
                    continue
                try:
                    path = child.resolve(strict=True)
                    if (
                        path.parent == base
                        and not path.name.startswith(".")
                        and path.is_dir()
                    ):
                        projects.add(path)
                except (OSError, RuntimeError):
                    continue
        except (OSError, RuntimeError):
            continue
    return sorted(projects)


def _fmt_cost(value: float) -> str:
    from agent_coder.llm.types import format_cost

    return format_cost(value)


def _session_summary(s: Session) -> str:
    icon = "📁"
    return (
        f"{icon} <b>{escape(s.title or '(без названия)')}</b>\n"
        f"   <code>{escape(s.id)}</code> · "
        f"{_fmt_cost(s.total_usage.cost)} · {s.age_str()}"
    )


def _get_active_session(chat_id: int) -> Session | None:
    if executor_state.get_executor(chat_id) == "codex":
        return None
    sid = tg_state.get_active_session(chat_id)
    if not sid:
        return None
    from agent_coder.llm.providers import executor_for

    session = Session.load(sid)
    if session is not None and (
        executor_for(session.model) != executor_state.get_executor(chat_id)
        or session.chat_id != chat_id
        or not executor_state.matches_project(chat_id, session.workspace)
    ):
        return None
    return session
