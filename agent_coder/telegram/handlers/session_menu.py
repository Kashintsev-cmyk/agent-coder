"""Меню сессии: модель, reasoning, verbosity, tier, web_search.

Все callbacks, которые меняют per-session настройки.
"""

from __future__ import annotations

import logging
from contextlib import suppress

from aiogram import F
from aiogram.types import CallbackQuery

from agent_coder.model_catalog import catalog
from agent_coder.models import feature_badges, get_model_name
from agent_coder.telegram import keyboards
from agent_coder.telegram.renderer import html_escape

from .shared import (
    _fmt_cost,
    _get_active_session,
    router,
)

logger = logging.getLogger(__name__)


# ---------- Меню сессии: модель, reasoning ----------


@router.callback_query(F.data == "menu_model")
async def cb_menu_model(query: CallbackQuery) -> None:
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет активной сессии", show_alert=True)
        return
    await query.message.edit_text(
        "🧠 <b>Выбор модели</b>\n\n"
        "Бейджи: 👁 vision · 🌐 web search · 🧠 reasoning · ⚙ reasoning levels · 🔧 tools\n\n"
        f"Текущая: <code>{session.model}</code>",
        reply_markup=keyboards.models_keyboard(session.model),
        parse_mode="HTML",
    )
    await query.answer()


@router.callback_query(F.data.startswith("info:"))
async def cb_model_info(query: CallbackQuery) -> None:
    """Карточка модели: описание + метрики + кнопки выбора/назад."""

    model_id = query.data.split(":", 1)[1]
    m = catalog.get(model_id)
    if m is None:
        await query.answer("Модель не найдена", show_alert=True)
        return

    session = _get_active_session(query.message.chat.id)
    is_current = bool(session and session.model == model_id)

    badges = feature_badges(m)
    badges_line = f" · {badges}" if badges else ""

    ctx = m.context
    ctx_str = f"{ctx:,}".replace(",", " ") if ctx else "—"

    lines = [
        f"🧠 <b>{html_escape(m.name)}</b>{badges_line}",
        "",
        html_escape(m.description) if m.description else "<i>(нет описания)</i>",
        "",
        f"📊 Контекст: <b>{ctx_str}</b> токенов",
        f"💰 Вход: <b>{m.input_price:.1f}₽</b> · Выход: <b>{m.output_price:.0f}₽</b> за 1M",
    ]
    if m.tag:
        lines.append(f"🏷 {html_escape(m.tag)}")
    # B1: режимы, для которых модель подходит (MODEL_MODE_FIT).
    from agent_coder.config import config as _cfg

    _fit_modes = _cfg.MODEL_MODE_FIT.get(model_id, [])
    if _fit_modes:
        lines.append(f"🎯 Подходит для: {', '.join(_fit_modes)}")
    if is_current:
        lines.append("")
        lines.append("✅ <b>Это текущая модель</b>")

    await query.message.edit_text(
        "\n".join(lines),
        reply_markup=keyboards.model_card_keyboard(model_id, is_current),
        parse_mode="HTML",
    )
    await query.answer()


@router.callback_query(F.data.startswith("setmodel:"))
async def cb_setmodel(query: CallbackQuery) -> None:
    model_id = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    session.model = model_id
    if (
        model_id
        in {
            "anthropic/claude-haiku-5.5",
            "anthropic/claude-sonnet-5.5",
            "anthropic/claude-opus-5.5",
        }
        and not session.verbosity
    ):
        session.verbosity = "low"
    # При смене модели не оставляем Claude 5.5 с `none`: минимальный
    # допустимый уровень для этих моделей — low.
    if (
        model_id
        in {
            "anthropic/claude-haiku-5.5",
            "anthropic/claude-sonnet-5.5",
            "anthropic/claude-opus-5.5",
        }
        and session.reasoning_effort == "none"
    ):
        session.reasoning_effort = "low"
    session.model_manual = True  # ручной выбор — роутер не перекрывает
    session.messages = []  # сбрасываем историю — модель поменялась
    session.save()
    await query.message.edit_text(
        f"✅ Модель: <b>{get_model_name(model_id)}</b>\n"
        f"<code>{model_id}</code>\n\n"
        f"История сообщений очищена.",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )
    await query.answer(f"→ {get_model_name(model_id)}")


@router.callback_query(F.data == "menu_reasoning")
async def cb_menu_reasoning(query: CallbackQuery) -> None:
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    m = catalog.get(session.model)
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for(session.model, bool(m and m.reasoning_effort))
    if not levels:
        await query.answer(
            "Модель не поддерживает настройку уровня reasoning", show_alert=True
        )
        return
    note = (
        "\n\n<i>none проверен на отдельных маршрутах RouterAI; "
        "другой endpoint может его игнорировать.</i>"
        if "none" in levels
        else ""
    )
    await query.message.edit_text(
        f"💭 <b>Уровень reasoning</b>\n\nТекущий: "
        f"<b>{session.reasoning_effort or 'не задано'}</b>"
        f"{note}",
        reply_markup=keyboards.reasoning_keyboard(
            session.reasoning_effort, levels=levels
        ),
        parse_mode="HTML",
    )
    await query.answer()


@router.callback_query(F.data.startswith("setreason:"))
async def cb_setreason(query: CallbackQuery) -> None:
    level = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    m = catalog.get(session.model)
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for(session.model, bool(m and m.reasoning_effort))
    if not levels or (level != "unset" and level not in levels):
        await query.answer("Этот уровень недоступен для модели", show_alert=True)
        return
    session.reasoning_effort = "" if level == "unset" else level
    session.save()
    await query.message.edit_text(
        f"✅ Reasoning: <b>{session.reasoning_effort or 'не задано'}</b>",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )
    await query.answer(f"→ {level}")


@router.callback_query(F.data == "menu_verbosity")
async def cb_menu_verbosity(query: CallbackQuery) -> None:
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    m = catalog.get(session.model)
    from agent_coder.models import VERBOSITY_SETTINGS_LEVELS, verbosity_levels_for

    levels = [
        level
        for level in verbosity_levels_for(session.model, bool(m and m.verbosity))
        if level in VERBOSITY_SETTINGS_LEVELS
    ]
    if not levels:
        await query.answer("Модель не поддерживает verbosity", show_alert=True)
        return
    cur = session.verbosity or ""
    await query.message.edit_text(
        f"📏 <b>Verbosity</b>\n\nТекущий: "
        f"<b>{session.verbosity or 'не задано'}</b>",
        reply_markup=keyboards.verbosity_keyboard(cur, levels=levels),
        parse_mode="HTML",
    )
    await query.answer()


@router.callback_query(F.data.startswith("setverbosity:"))
async def cb_setverbosity(query: CallbackQuery) -> None:
    level = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    m = catalog.get(session.model)
    from agent_coder.models import VERBOSITY_SETTINGS_LEVELS, verbosity_levels_for

    levels = [
        level
        for level in verbosity_levels_for(session.model, bool(m and m.verbosity))
        if level in VERBOSITY_SETTINGS_LEVELS
    ]
    if level != "unset" and level not in levels:
        await query.answer(
            "Этот уровень verbosity недоступен для модели", show_alert=True
        )
        return
    session.verbosity = "" if level == "unset" else level
    session.save()
    await query.message.edit_text(
        f"✅ Verbosity: <b>{session.verbosity or 'не задано'}</b>",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )
    await query.answer(f"→ {level}")


@router.callback_query(F.data == "menu_deepseek_thinking")
async def cb_menu_deepseek_thinking(query: CallbackQuery) -> None:
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    if session.model != "deepseek/deepseek-v4.1-flash-1017":
        await query.answer("Настройка доступна только для DeepSeek V4.1 Flash", show_alert=True)
        return
    state = "не задано" if session.deepseek_thinking is None else (
        "on" if session.deepseek_thinking else "off"
    )
    await query.message.edit_text(
        f"🧠 <b>DeepSeek thinking</b>\n\nТекущий режим: <b>{state}</b>",
        reply_markup=keyboards.deepseek_thinking_keyboard(session.deepseek_thinking),
        parse_mode="HTML",
    )
    await query.answer()


@router.callback_query(F.data.startswith("setdeepseekthinking:"))
async def cb_set_deepseek_thinking(query: CallbackQuery) -> None:
    value = query.data.split(":", 1)[1]
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    if session.model != "deepseek/deepseek-v4.1-flash-1017":
        await query.answer("Настройка доступна только для DeepSeek V4.1 Flash", show_alert=True)
        return
    if value not in ("on", "off"):
        await query.answer("Неизвестное значение thinking", show_alert=True)
        return
    session.deepseek_thinking = value == "on"
    session.save()
    await query.message.edit_text(
        f"✅ DeepSeek thinking: <b>{value}</b>",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )
    await query.answer(f"→ {value}")


@router.callback_query(F.data == "tier_toggle")
async def cb_tier_toggle(query: CallbackQuery) -> None:
    """Циклическое переключение service_tier: default → flex → priority."""
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    from agent_coder.config import config as _cfg
    from agent_coder.telegram.keyboards import TIER_CYCLE

    cur = session.service_tier or _cfg.SERVICE_TIER
    if cur not in TIER_CYCLE:
        cur = "default"
    nxt = TIER_CYCLE[(TIER_CYCLE.index(cur) + 1) % len(TIER_CYCLE)]
    session.set_service_tier(nxt)
    session.save()
    with suppress(Exception):
        await query.message.edit_reply_markup(
            reply_markup=keyboards.session_menu_keyboard(session)
        )
    await query.answer(f"Service tier: {nxt}")


@router.callback_query(F.data == "session_back")
async def cb_session_back(query: CallbackQuery) -> None:
    session = _get_active_session(query.message.chat.id)
    if not session:
        await query.answer("Нет сессии", show_alert=True)
        return
    await query.message.edit_text(
        f"Сессия: <b>{session.title}</b>\n"
        f"<code>{session.id}</code> · {session.mode.value}\n"
        f"Стоимость: {_fmt_cost(session.total_usage.cost)}",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )
    await query.answer()
