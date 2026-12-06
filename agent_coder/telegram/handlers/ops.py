"""Хендлеры меню /server (read-only диагностика).

Выполняют shell-команды напрямую, минуя LLM. Сгруппированы по категориям
через server_ops.SERVER_GROUPS.
"""

from __future__ import annotations

import tempfile

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from agent_coder.shell_runner import run_shell
from agent_coder.telegram import keyboards
from agent_coder.telegram.renderer import html_escape

from .shared import router

# ---------- Server menu ----------


@router.message(Command("server"))
async def cmd_server(message: Message) -> None:
    """Открывает меню серверной диагностики."""
    await message.answer(
        "🖥 <b>Сервер</b>\n\n"
        "Быстрая диагностика. Команды выполняются мгновенно, "
        "без обращения к модели и без подтверждений.",
        reply_markup=keyboards.server_menu_keyboard(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("srv_grp:"))
async def cb_server_group(query: CallbackQuery) -> None:
    """Открывает подменю группы серверных команд."""
    group = query.data.split(":", 1)[1]
    from agent_coder.server_ops import ops_in_group

    if not ops_in_group(group):
        await query.answer("Пустая группа", show_alert=True)
        return
    try:
        await query.message.edit_reply_markup(
            reply_markup=keyboards.server_group_keyboard(group),
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await query.answer()


@router.callback_query(F.data == "srv_back")
async def cb_server_back(query: CallbackQuery) -> None:
    """Возврат из подменю группы к списку групп."""
    try:
        await query.message.edit_reply_markup(
            reply_markup=keyboards.server_menu_keyboard(),
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await query.answer()


@router.callback_query(F.data.startswith("srv:"))
async def cb_server_op(query: CallbackQuery) -> None:
    from agent_coder.server_ops import find_op, op_group

    op_id = query.data.split(":", 1)[1]
    op = find_op(op_id)
    if op is None:
        await query.answer("Неизвестная команда", show_alert=True)
        return

    op_kb = keyboards.server_group_keyboard(op_group(op_id))

    await query.answer(f"Выполняю: {op.label}")
    await query.message.edit_text(
        f"🖥 <b>{op.label}</b> — {op.description}\n\n"
        f"<code>$ {op.cmd}</code>\n\n"
        f"⏳ Выполняю...",
        parse_mode="HTML",
    )

    # Выполняем напрямую, минуя LLM
    result = await run_shell(op.cmd, cwd=tempfile.gettempdir(), timeout=30)
    if result.timed_out:
        await query.message.edit_text(
            f"🖥 <b>{op.label}</b>\n\n⏱ {result.error}",
            reply_markup=op_kb,
            parse_mode="HTML",
        )
        return
    if result.error:
        await query.message.edit_text(
            f"🖥 <b>{op.label}</b>\n\n❌ Ошибка: <code>{html_escape(result.error)}</code>",
            reply_markup=op_kb,
            parse_mode="HTML",
        )
        return

    output = result.output
    if len(output) > 3500:
        output = output[:3500] + "\n... (обрезано)"

    await query.message.edit_text(
        f"🖥 <b>{op.label}</b> — {op.description}\n\n<pre>{html_escape(output)}</pre>",
        reply_markup=op_kb,
        parse_mode="HTML",
    )
