"""«Задача под ключ» в Telegram: тонкая обёртка над agent_coder.turnkey.

Здесь только перевод: текст задачи → ядро, статусы и отчёт ядра → сообщения,
нажатие кнопки → ``turnkey.act``. Логика копии, проверок, публикации и
слияния живёт в ядре и одинакова для Telegram и веба.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from aiogram import Bot, F
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from agent_coder import task_pipeline as tp
from agent_coder import turnkey as core
from agent_coder.telegram import codex_runtime, executor_state

from .shared import _get_active_session, _running, router

logger = logging.getLogger(__name__)

TURNKEY_ENV = core.TURNKEY_ENV
_enabled: dict[int, bool] = {}


def enabled(chat_id: int) -> bool:
    return _enabled.get(chat_id, core.enabled())


def keyboard(reply: core.Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    slug = reply.slug or "-"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=b.text, callback_data=f"tk:{b.action}:{slug}")]
            for b in reply.buttons
        ]
    )


async def send(bot: Bot, chat_id: int, reply: core.Reply) -> None:
    await bot.send_message(
        chat_id, reply.text, reply_markup=keyboard(reply), parse_mode=None
    )


class _ChatUi:
    def __init__(self, bot: Bot, chat_id: int) -> None:
        self.bot, self.chat_id = bot, chat_id

    async def status(self, text: str) -> None:
        await self.bot.send_message(self.chat_id, text, parse_mode=None)


def _open_turn(bot: Bot, chat_id: int, request: str) -> core.OpenTurn:
    executor = executor_state.get_executor(chat_id)

    async def open_turn(prepared: tp.Prepared, new: bool) -> core.Turn:
        if new:
            await _activate(
                chat_id, executor, prepared.clone, prepared.task or prepared.slug
            )

        async def turn(prompt: str, attempt: int) -> None:
            await _execute(
                bot, chat_id, executor, prepared, prompt, f"{request}-{attempt}"
            )

        return turn

    return open_turn


async def _activate(chat_id: int, executor: str, clone: Path, title: str) -> None:
    """Новая сессия в копии; история исходной сессии не переносится."""
    if executor == "codex":
        manager = codex_runtime.manager()
        if clone not in manager.workspaces or not manager.can_write(clone):
            raise ValueError("Копия не разрешена Codex")
        session = await manager.create_session(codex_runtime.owner(chat_id), clone)
        executor_state.set_project(chat_id, clone)
        executor_state.set_codex_session(chat_id, session.id)
        return
    from .project_utils import _new_agent_session

    _new_agent_session(chat_id, clone, title=title[:60])


async def _execute(
    bot: Bot,
    chat_id: int,
    executor: str,
    prepared: tp.Prepared,
    prompt: str,
    request: str,
) -> None:
    if executor == "codex":
        from .task import _run_codex

        sid = executor_state.get_codex_session(chat_id)
        if not sid:
            raise ValueError("Сессия Codex для копии не выбрана")
        await _run_codex(
            bot, chat_id, sid, prompt, request, expected_workspace=prepared.clone
        )
        return
    from .task import _run_task

    session = _get_active_session(chat_id)
    if session is None or Path(session.workspace).resolve() != prepared.clone:
        raise ValueError("Активная сессия не в копии задачи")
    await _run_task(bot, chat_id, session, prompt)


async def run(
    bot: Bot, chat_id: int, task: str, request: str, decision: core.Route, source: Path
) -> None:
    try:
        reply = await core.run(
            task,
            decision,
            source=source,
            ui=_ChatUi(bot, chat_id),
            open_turn=_open_turn(bot, chat_id, request),
        )
        await send(bot, chat_id, reply)
    except asyncio.CancelledError:
        await bot.send_message(chat_id, "⏹ Задача под ключ остановлена.")
        raise
    except Exception as exc:
        logger.warning("Turnkey task failed", exc_info=True)
        await bot.send_message(
            chat_id,
            f"❌ Задача под ключ остановлена: {core.redact(str(exc))[:800]}",
            parse_mode=None,
        )


async def _offer_push_after(bot: Bot, chat_id: int, path: Path, before: int) -> None:
    """После обычной задачи: появились новые коммиты — предложить push кнопкой."""
    await asyncio.sleep(1)
    job = _running.get(chat_id)
    if job is not None:
        with contextlib.suppress(BaseException):
            await asyncio.shield(job)
    after = await asyncio.to_thread(core.commits_ahead, path)
    offer = core.push_offer(path, before, after)
    if offer is not None:
        await send(bot, chat_id, offer)


async def maybe_start(bot: Bot, message: Message, task: str) -> bool:
    """True, если задачу взял конвейер; False — обычный запуск."""
    chat_id = message.chat.id
    if not enabled(chat_id) or not task.strip() or task.lstrip().startswith("/"):
        return False
    project = executor_state.get_project(chat_id)
    if project is None:
        return False
    path = Path(project).resolve()
    decision = core.route(task, path)
    if decision.notice:
        await message.answer(decision.notice)
    if decision.mode == "direct":
        if core.tracks_push(path):
            before = await asyncio.to_thread(core.commits_ahead, path)
            asyncio.create_task(_offer_push_after(bot, chat_id, path, before))
        return False
    running = _running.get(chat_id)
    if running and not running.done():
        await message.answer("⚠️ Другая задача уже выполняется. /cancel чтобы прервать.")
        return True
    job = asyncio.create_task(
        run(bot, chat_id, task, str(message.message_id), decision, path)
    )
    _running[chat_id] = job
    if executor_state.get_executor(chat_id) == "codex":
        codex_runtime.jobs.add(job)
        job.add_done_callback(codex_runtime.jobs.discard)
    return True


@router.callback_query(F.data.startswith("tk:"))
async def cb_turnkey(query: CallbackQuery) -> None:
    _, action, slug = (query.data or "").split(":", 2)
    await query.answer()
    message = query.message
    if not isinstance(message, Message):
        return
    if action == "push":
        from agent_coder.telegram.git_operations import prompt_operation

        await prompt_operation(message.model_copy(update={"text": "/push"}), "push")
        return
    if action.startswith("restart."):
        await message.answer("🔄 Перезапускаю…", parse_mode=None)
    try:
        reply = await core.act(slug, action)
    except Exception as exc:
        await message.answer(f"❌ {core.redact(str(exc))[:800]}", parse_mode=None)
        return
    await message.answer(reply.text, reply_markup=keyboard(reply), parse_mode=None)
