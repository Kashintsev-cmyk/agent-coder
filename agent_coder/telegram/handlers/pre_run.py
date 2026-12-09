"""Per-message выбор reasoning перед запуском задачи.

Поток: пользователь пишет задачу → бот показывает кнопки уровней →
пользователь выбирает → задача запускается с выбранным reasoning_effort,
не меняя session.reasoning_effort.
"""

from __future__ import annotations

import logging
import uuid

from aiogram import F
from aiogram.types import CallbackQuery, Message

from agent_coder.models import reasoning_levels_for
from agent_coder.telegram import keyboards
from agent_coder.telegram.handlers.shared import _get_active_session, router

logger = logging.getLogger(__name__)

# «Сложные» маркеры — для них показываем выбор reasoning.
_COMPLEX_MARKERS = (
    "архитектур",
    "рефактор",
    "перепиши",
    "спроектируй",
    "оптимизир",
    "проанализируй",
    "исследуй",
    "разберись",
    "почему",
    "как лучше",
    "стратег",
    "план",
    "спроектировать",
    "улучши",
)

_pending: dict[str, dict] = {}


def _is_complex(text: str) -> bool:
    """Показать выбор reasoning, только если задача действительно сложная."""
    t = text.lower()
    if len(text) > 200:
        return True
    return any(m in t for m in _COMPLEX_MARKERS)


def register_pending(
    task_id: str,
    *,
    chat_id: int,
    text: str,
    images: list | None,
    message_id: int,
) -> None:
    _pending[task_id] = {
        "chat_id": chat_id,
        "text": text,
        "images": images,
        "message_id": message_id,
    }


def pop_pending(task_id: str) -> dict | None:
    return _pending.pop(task_id, None)


async def maybe_offer_reasoning(
    message: Message,
    *,
    session,
    text: str,
    images: list | None,
    supports_effort: bool = False,
) -> bool:
    """Если задача сложная и модель поддерживает reasoning — показать кнопки.

    `supports_effort` — фактическая поддержка из каталога
    (`catalog.get(model).reasoning_effort`). Без неё не показываем:
    иначе кнопки появятся у модели, которая не принимает effort.

    Возвращает True, если показали (запуск откладывается до выбора).
    """
    if not reasoning_levels_for(session.model, supports_effort):
        return False
    if not _is_complex(text):
        return False
    task_id = uuid.uuid4().hex[:8]
    register_pending(
        task_id,
        chat_id=message.chat.id,
        text=text,
        images=images,
        message_id=getattr(message, "message_id", 0),
    )
    default = session.reasoning_effort or "none"
    await message.answer(
        "💭 <b>Выберите уровень рассуждения для этой задачи:</b>\n"
        "Уровень применится только к этому запуску, настройку сессии не меняет.",
        reply_markup=keyboards.pre_run_reasoning_keyboard(
            session.model, default, task_id=task_id
        ),
        parse_mode="HTML",
    )
    return True


@router.callback_query(F.data.startswith("pre_run_reason:"))
async def cb_pre_run_reason(query: CallbackQuery) -> None:
    _, _, task_id, level = query.data.split(":", 3)
    pending = pop_pending(task_id)
    if not pending:
        await query.answer("Задача устарела — отправьте ещё раз.", show_alert=True)
        return
    session = _get_active_session(pending["chat_id"])
    if session is None:
        await query.answer("Нет активной сессии.", show_alert=True)
        return
    await query.message.edit_text(
        f"💭 Reasoning: <b>{level}</b> — запускаю задачу…",
        parse_mode="HTML",
    )
    await query.answer()

    import asyncio

    from agent_coder.telegram.handlers.task import _run_task

    task = asyncio.create_task(
        _run_task(
            query.bot,
            pending["chat_id"],
            session,
            pending["text"],
            images=pending["images"],
            reasoning_override=level,
        )
    )
    from agent_coder.telegram.handlers.shared import _running

    _running[pending["chat_id"]] = task


@router.callback_query(F.data.startswith("pre_run_cancel:"))
async def cb_pre_run_cancel(query: CallbackQuery) -> None:
    _, _, task_id = query.data.split(":", 2)
    pop_pending(task_id)
    await query.message.edit_text("❌ Задача отменена.")
    await query.answer()
