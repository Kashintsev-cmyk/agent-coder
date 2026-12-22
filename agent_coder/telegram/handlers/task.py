"""Обработчики задач агента: текст, файл, фото, вопрос.

Также содержит запуск задачи (_run_task).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from aiogram import Bot, F
from aiogram.types import CallbackQuery, Message

from agent_coder.agent.loop import summarize_result as loop_result_summary
from agent_coder.agent.runtime import AgentRuntime, AgentTask
from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.tasks.journal import TaskConflict
from agent_coder.telegram import codex_runtime, executor_state, keyboards
from agent_coder.telegram.renderer import html_escape
from agent_coder.tools import ToolRegistry, build_registry

from .runner import _TaskRunner
from .shared import (
    _get_active_session,
    _running,
    _shutting_down,
    router,
)

logger = logging.getLogger(__name__)


# ---------- Основной обработчик задачи ----------

_PHOTO_MAX_BYTES = 5 * 1024 * 1024


# ---------- Пакетная обработка (альбомы) ----------
#
# Telegram присылает альбом (media_group) как НЕСКОЛЬКО отдельных Message с
# общим `media_group_id` — по одному на элемент. Без склейки первое фото
# стартовало задачу, а остальные получали «Другая задача уже выполняется»:
# юзер отправлял 5 скриншотов и модель видела один.
#
# Склейка: копим элементы по media_group_id и запускаем ОДНУ задачу через
# _ALBUM_DEBOUNCE_SEC после последнего пришедшего. Задержка нужна потому, что
# Telegram не сообщает «альбом закончился» — только отдельные сообщения.
_ALBUM_DEBOUNCE_SEC = 1.2
# Больше в один запрос не влезет по контексту: 10 изображений ≈ 10 × ~1.5K
# токенов только на картинки, плюс история сессии.
_ALBUM_MAX_ITEMS = 10


@dataclass
class _AlbumBuffer:
    """Накопитель элементов одного альбома.

    Изображения и текстовые документы копятся раздельно, но уезжают в одной
    задаче: юзер прислал пачку скриншотов/логов — это одна проблема, а не N.
    """

    chat_id: int
    session_id: str
    items: list[Path] = field(default_factory=list)  # изображения (пути)
    texts: list[tuple[str, str]] = field(default_factory=list)  # (имя, содержимое)
    caption: str = ""
    timer: asyncio.Task | None = None

    @property
    def total(self) -> int:
        return len(self.items) + len(self.texts)


_albums: dict[str, _AlbumBuffer] = {}


def _album_key(message: Message) -> str | None:
    """Ключ альбома: ``chat_id:media_group_id``. None — не альбом."""
    gid = getattr(message, "media_group_id", None)
    if not gid:
        return None
    return f"{message.chat.id}:{gid}"


def _album_task_text(buf: _AlbumBuffer) -> str:
    """Текст задачи для альбома: подпись юзера + все текстовые файлы."""
    parts: list[str] = []
    if buf.caption.strip():
        parts.append(buf.caption.strip())
    if buf.texts:
        # Заголовок на каждый файл: модель должна понимать, где чей кусок.
        for name, content in buf.texts:
            parts.append(f"=== {name} ===\n{content}")
    if parts:
        return "\n\n".join(parts)
    n = len(buf.items)
    return (
        f"Посмотри на {n} изображений и учти их все в задаче. "
        f"Если они относятся к одной проблеме — опиши общее и различия."
    )


def _album_source_note(buf: _AlbumBuffer) -> str:
    """Короткое описание вложения для статус-сообщения."""
    bits: list[str] = []
    if buf.items:
        bits.append(f"{len(buf.items)} изображений")
    if buf.texts:
        bits.append(f"{len(buf.texts)} файлов")
    return " + ".join(bits) if bits else "альбом"


async def _flush_album(key: str, bot: Bot, message: Message) -> None:
    """Запустить задачу по накопленному альбому и очистить буфер."""
    buf = _albums.pop(key, None)
    if buf is None or buf.total == 0:
        return
    session = _get_active_session(buf.chat_id)
    if session is None or session.id != buf.session_id:
        # Сессию успели сменить/закрыть, пока копился альбом.
        return
    await _start_task(
        bot,
        message,
        _album_task_text(buf),
        source_note=_album_source_note(buf),
        images=list(buf.items) or None,
    )


async def _collect_album_item(
    key: str,
    message: Message,
    bot: Bot,
    session: Session,
    path: Path,
    *,
    text: tuple[str, str] | None = None,
) -> bool:
    """Добавить элемент в альбом и (пере)запустить дебаунс.

    ``path`` — сохранённое изображение (для фото). Для документов передаётся
    ``text=(имя, содержимое)``, а ``path`` игнорируется.

    Возвращает True, если элемент ушёл в альбом (задачу запустит таймер),
    False — альбом переполнен, элемент отброшен.
    """
    buf = _albums.get(key)
    if buf is None:
        buf = _AlbumBuffer(chat_id=message.chat.id, session_id=session.id)
        _albums[key] = buf
    if buf.total >= _ALBUM_MAX_ITEMS:
        return False
    if text is not None:
        buf.texts.append(text)
    else:
        buf.items.append(path)
    caption = (message.caption or "").strip()
    if caption and not buf.caption:
        buf.caption = caption
    if buf.timer is not None:
        buf.timer.cancel()

    async def _debounced() -> None:
        # Отмена таймера (пришёл следующий элемент альбома) — штатный путь:
        # CancelledError пробрасывается из sleep, и flush не выполняется.
        await asyncio.sleep(_ALBUM_DEBOUNCE_SEC)
        try:
            await _flush_album(key, bot, message)
        except Exception:
            # Фоновая задача: исключение здесь никто не увидит (task-объект
            # теряется), а юзер остался бы без ответа — логируем.
            logger.exception("album flush failed (key=%s)", key)

    buf.timer = asyncio.create_task(_debounced())
    return True


@router.message(F.photo)
async def handle_task_photo(message: Message, bot: Bot) -> None:
    """Приём фото: одиночное — сразу задача, альбом — склейка."""
    if executor_state.get_executor(message.chat.id) == "codex":
        await message.answer("Codex пока принимает только текст.")
        return
    session = _get_active_session(message.chat.id)
    if session is None:
        await message.answer("Сначала выбери проект: /projects")
        return

    # Проверка: модель должна поддерживать vision
    from agent_coder.model_catalog import catalog

    m = catalog.get(session.model)
    if not (m and m.vision):
        name = m.name if m else session.model
        await message.answer(
            f"⚠️ Модель <b>{html_escape(name)}</b> не принимает изображения.\n"
            f"Смени модель на vision-способную (бейдж 👁).",
            parse_mode="HTML",
        )
        return

    # Берём максимальное разрешение — последний элемент в message.photo
    photo = message.photo[-1] if message.photo else None
    if photo is None:
        await message.answer("⚠️ Не удалось прочитать фото.")
        return

    if photo.file_size and photo.file_size > _PHOTO_MAX_BYTES:
        await message.answer(
            f"⚠️ Фото слишком большое: {photo.file_size // 1024} КБ "
            f"(макс. {_PHOTO_MAX_BYTES // 1024} КБ)."
        )
        return

    try:
        buf = await bot.download(photo)
        data = buf.read() if buf is not None else b""
    except Exception as e:
        logger.exception("photo download failed")
        await message.answer(
            f"❌ Не удалось скачать фото: <code>{html_escape(str(e))}</code>",
            parse_mode="HTML",
        )
        return

    if not data:
        await message.answer("⚠️ Пустое фото.")
        return

    path = session.save_media(data, ext="jpg")

    key = _album_key(message)
    if key is not None:
        if await _collect_album_item(key, message, bot, session, path):
            return  # запустит дебаунс-таймер
        await message.answer(
            f"⚠️ В альбоме больше {_ALBUM_MAX_ITEMS} файлов — "
            f"лишние пропущены. Отправь остальные отдельным сообщением."
        )
        return

    caption = (message.caption or "").strip()
    task_text = caption or "Посмотри на изображение и учти его в задаче."

    await _start_task(
        bot,
        message,
        task_text,
        source_note=f"фото <code>{path.name}</code>",
        images=[path],
    )


@router.callback_query(F.data.startswith("continue_task:"))
async def cb_continue_task(query: CallbackQuery, bot: Bot) -> None:
    """Кнопка «▶️ Продолжить» после достижения лимита итераций."""
    from agent_coder.telegram import state as tg_state

    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer("Кнопка устарела — отправь новый запрос", show_alert=True)
        return
    _, sid, task_id = parts
    session = Session.load(sid)
    if session is None:
        await query.answer("Сессия не найдена", show_alert=True)
        return
    if session.task_state.get("id") != task_id:
        await query.answer("Эта задача уже закрыта или изменена", show_alert=True)
        return

    from agent_coder.llm.providers import executor_for

    chat_id = query.message.chat.id
    if (
        executor_for(getattr(session, "model", ""))
        != executor_state.get_executor(chat_id)
        or session.chat_id != chat_id
        or executor_state.get_executor(chat_id) == "codex"
        or (
            executor_state.get_project(chat_id) is not None
            and not executor_state.matches_project(chat_id, session.workspace)
        )
    ):
        await query.answer("Недоступная сессия или исполнитель", show_alert=True)
        return
    if _running.get(chat_id) and not _running[chat_id].done():
        await query.answer("Другая задача уже выполняется", show_alert=True)
        return

    tg_state.set_active_session(chat_id, sid)

    # Снимаем кнопки, чтобы не нажали дважды
    with suppress(Exception):
        await query.message.edit_reply_markup(reply_markup=None)
    await query.answer("Продолжаю…")

    # Запускаем «продолжи» как обычную задачу
    task = asyncio.create_task(
        _run_task(bot, chat_id, session, "продолжи", images=None, continuation=True)
    )
    _running[chat_id] = task


@router.message(F.text & ~F.text.startswith("/"))
async def handle_task(message: Message, bot: Bot) -> None:
    chat_id = message.chat.id
    if executor_state.get_executor(chat_id) == "codex":
        await _start_codex_task(bot, message, message.text or "")
        return
    if executor_state.get_executor(chat_id) == "claude":
        from agent_coder.telegram import claude_task

        await claude_task.start(bot, message, message.text or "")
        return
    await _start_task(bot, message, message.text or "")


async def _start_codex_task(bot: Bot, message: Message, prompt: str) -> None:
    chat_id = message.chat.id
    if message.chat.type != "private" or chat_id != config.TELEGRAM_USER_ID:
        return
    if executor_state.get_executor(chat_id) != "codex":
        return
    if not codex_runtime.available():
        await message.answer("Codex недоступен.")
        return

    sid = executor_state.get_codex_session(chat_id)
    if not sid or len(codex_runtime.jobs) >= 2:
        await message.answer(
            "Выбери сессию в /sessions или дождись свободного места (2 задачи)."
        )
        return

    if not prompt.strip():
        return

    job = asyncio.create_task(
        _run_codex(
            bot,
            chat_id,
            sid,
            prompt,
            str(message.message_id),
            expected_workspace=executor_state.get_project(chat_id),
        )
    )
    codex_runtime.jobs.add(job)
    job.add_done_callback(codex_runtime.jobs.discard)


async def _run_codex(
    bot: Bot,
    chat_id: int,
    sid: str,
    prompt: str,
    request_id: str,
    *,
    expected_workspace: Path | None = None,
) -> None:
    from agent_coder.codex.limits import quota_message
    from agent_coder.codex.manager import QuotaAdmissionError
    from agent_coder.telegram.codex_monitor import Monitor, answer
    from agent_coder.workspace_lock import WorkspaceBusy

    monitor = None
    publisher = None
    status = "Ошибка запуска"
    text = ""
    try:
        session = await codex_runtime.manager().get_session(
            codex_runtime.owner(chat_id), sid
        )
        if expected_workspace is not None and session.workspace != expected_workspace:
            status = "Выбери сессию для текущего проекта в /sessions"
            return
        if session.status.value != "ready":
            status = "Проверь сессию в /sessions"
            return
        workspace = session.workspace
        monitor = Monitor(bot, chat_id, workspace.name, sid)
        publisher = asyncio.create_task(monitor.publish())

        async def show_reasoning(summary: str) -> None:
            from agent_coder.telegram import renderer
            from agent_coder.telegram.codex_monitor import deliver
            from agent_coder.telegram.text_chunks import split_text

            for part in split_text(summary, limit=1800):
                block = renderer.render_reasoning(part)
                if block:
                    try:
                        await deliver(
                            bot.send_message,
                            chat_id,
                            block,
                            parse_mode="HTML",
                        )
                    except Exception:
                        logger.warning("Codex summary delivery failed")
                        break

        async def show_assistant(text: str) -> None:
            await answer(bot, chat_id, text)

        def show_quota(decision):
            async def notify():
                with suppress(Exception):
                    await bot.send_message(
                        chat_id, quota_message(decision), parse_mode=None
                    )

            task = asyncio.create_task(notify())
            codex_runtime.alerts.add(task)
            task.add_done_callback(codex_runtime.alerts.discard)

        text, status = await codex_runtime.execute(
            chat_id,
            prompt,
            request_id,
            monitor,
            session_id=sid,
            on_reasoning=show_reasoning,
            on_assistant_text=show_assistant,
            on_quota=show_quota,
        )
    except QuotaAdmissionError as exc:
        status = str(exc)
    except WorkspaceBusy:
        status = "Рабочая копия занята"
    except asyncio.CancelledError:
        status = "Остановка запрошена"
        raise
    except Exception:
        logger.warning("Codex task failed")
    finally:
        if monitor and publisher:
            monitor.finish(status)
            with suppress(Exception):
                await asyncio.wait_for(publisher, 30)
        else:
            await bot.send_message(chat_id, status)
    if text:
        await answer(bot, chat_id, text)


@router.callback_query(F.data.startswith("cxstop:"))
async def cb_codex_stop(query: CallbackQuery) -> None:
    message = query.message
    if (
        not isinstance(message, Message)
        or message.chat.type != "private"
        or query.from_user.id != message.chat.id
    ):
        await query.answer("Недоступно")
        return
    chat = message.chat.id
    target = (query.data or "").split(":")[-1]
    if target not in [t for (c, _), t in codex_runtime._active.items() if c == chat]:
        await query.answer("Задача уже завершена")
        return
    await query.answer("Остановка запрошена")
    await codex_runtime.manager().cancel(codex_runtime.owner(chat), target)


# Лимит размера файла-промта (байт). Telegram Bot API и сам отдаёт файлы
# до 20 МБ, но промт такого размера бессмыслен — ограничиваемся 1 МБ.
_PROMPT_FILE_MAX_BYTES = 1024 * 1024

_PROMPT_FILE_EXT = {
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".json",
    ".yaml",
    ".yml",
    ".py",
    ".js",
    ".ts",
    ".sh",
}


@router.message(F.document)
async def handle_task_document(message: Message, bot: Bot) -> None:
    """Приём длинного промта файлом (.txt/.md и т.п.).

    Telegram ограничивает текст сообщения 4096 символами, поэтому длинные
    промты удобнее отправлять документом. Подпись к файлу (caption), если
    есть, добавляется перед содержимым как инструкция.
    """
    is_codex = executor_state.get_executor(message.chat.id) == "codex"
    if is_codex:
        if message.chat.type != "private" or message.chat.id != config.TELEGRAM_USER_ID:
            return
        if not codex_runtime.available():
            await message.answer("Codex недоступен.")
            return
        if not executor_state.get_codex_session(message.chat.id):
            await message.answer("Сначала выбери сессию: /sessions")
            return
        if message.media_group_id:
            await message.answer("Для Codex отправляй документы по одному.")
            return

    doc = message.document
    if doc is None:
        return

    session = None if is_codex else _get_active_session(message.chat.id)
    if not is_codex and session is None:
        await message.answer("Сначала выбери проект: /projects")
        return

    name = doc.file_name or "prompt.txt"
    ext = Path(name).suffix.lower()
    if ext not in _PROMPT_FILE_EXT and ext != "":
        await message.answer(
            f"⚠️ Неизвестный тип файла: <code>{html_escape(name)}</code>\n"
            f"Поддерживаются текстовые форматы: "
            f"<code>{', '.join(sorted(_PROMPT_FILE_EXT))}</code>",
            parse_mode="HTML",
        )
        return

    if doc.file_size and doc.file_size > _PROMPT_FILE_MAX_BYTES:
        await message.answer(
            f"⚠️ Файл слишком большой: {doc.file_size // 1024} КБ "
            f"(макс. {_PROMPT_FILE_MAX_BYTES // 1024} КБ).",
        )
        return

    if not (doc.mime_type or "").startswith("text/") and ext == "":
        await message.answer("⚠️ Пришли промт текстовым файлом (.txt/.md).")
        return

    try:
        buf = await bot.download(doc)
        raw = buf.read(_PROMPT_FILE_MAX_BYTES + 1) if buf is not None else b""
        if len(raw) > _PROMPT_FILE_MAX_BYTES:
            await message.answer("Файл превышает лимит 1 МБ.")
            return
        content = raw.decode("utf-8-sig", errors="replace")
    except Exception as e:
        logger.exception("prompt file download failed")
        await message.answer(
            f"❌ Не удалось скачать файл: <code>{html_escape(str(e))}</code>",
            parse_mode="HTML",
        )
        return

    content = content.strip()
    if not content:
        await message.answer("⚠️ Файл пустой.")
        return

    caption = (message.caption or "").strip()

    if is_codex:
        task_text = f"{caption}\n\n{content}" if caption else content
        await _start_codex_task(bot, message, task_text)
        return

    if not (session is not None):
        raise RuntimeError("Session unavailable")

    # Альбом документов: копим и запускаем ОДНУ задачу со всеми файлами —
    # юзер прислал пачку логов/конфигов, это одна проблема, а не N задач.
    album_key = _album_key(message)
    if album_key is not None:
        if await _collect_album_item(
            album_key, message, bot, session, Path(), text=(name, content)
        ):
            return  # задачу запустит дебаунс-таймер
        await message.answer(
            f"⚠️ В альбоме больше {_ALBUM_MAX_ITEMS} файлов — "
            f"лишние пропущены. Отправь остальные отдельным сообщением."
        )
        return

    task_text = f"{caption}\n\n{content}" if caption else content

    from agent_coder.agent.compression import would_exceed_soft_limit

    registry = build_registry()
    if would_exceed_soft_limit(session, task_text, tools=registry.openai_schemas()):
        await message.answer(
            "⚠️ Документ вместе с историей сессии превышает безопасный порог "
            "контекста для выбранной модели. Раздели файл на несколько частей "
            "или сократи/суммируй его и отправь нужный фрагмент. Автоматическая "
            "суммаризация файла не запускается."
        )
        return

    await _start_task(
        bot,
        message,
        task_text,
        source_note=f"файл <code>{html_escape(name)}</code>",
        registry=registry,
    )


async def _start_task(
    bot: Bot,
    message: Message,
    task_text: str,
    source_note: str = "",
    images: list[Path] | None = None,
    *,
    registry: ToolRegistry | None = None,
) -> None:
    """Общая точка запуска задачи (из текста или из файла-промта)."""
    chat_id = message.chat.id
    if executor_state.get_executor(chat_id) == "codex":
        await message.answer("Эта задача требует Agent Coder.")
        return
    session = _get_active_session(chat_id)
    if session is None:
        await message.answer(
            "Сначала выбери проект: /projects",
        )
        return

    if not task_text.strip() and not images:
        await message.answer("⚠️ Пустой запрос.")
        return

    running = _running.get(chat_id)
    if running and not running.done():
        await message.answer("⚠️ Другая задача уже выполняется. /cancel чтобы прервать.")
        return

    if source_note:
        await message.answer(
            f"📄 Принят {source_note} · {len(task_text)} символов",
            parse_mode="HTML",
        )

    # Запускаем задачу сразу; уровень reasoning настраивается через меню или /reasoning.
    task = asyncio.create_task(
        _run_task(
            bot,
            chat_id,
            session,
            task_text,
            images=images,
            registry=registry,
        )
    )
    _running[chat_id] = task


# ---------- Запуск задачи ----------


async def _run_task(
    bot: Bot,
    chat_id: int,
    session: Session,
    task_text: str,
    images: list[Path] | None = None,
    *,
    continuation: bool = False,
    reasoning_override: str | None = None,
    registry: ToolRegistry | None = None,
) -> None:
    """Точка входа задачи.

    ВАЖНО: даже если не удалось отправить статус-сообщение или поднять
    AgentRuntime, _running[chat_id] должен быть очищен — иначе чат навсегда
    получит «Другая задача уже выполняется» и придётся рестартовать бота.
    """
    agent: AgentRuntime | None = None
    runner: _TaskRunner | None = None
    journal_task: AgentTask | None = None
    result = None
    status = "error"
    error = ""
    try:
        from agent_coder.llm.providers import executor_for

        if executor_state.get_executor(chat_id) != executor_for(
            getattr(session, "model", "")
        ):
            await bot.send_message(chat_id, "Эта задача требует Agent Coder.")
            return
        try:
            journal_task = await AgentTask.begin(
                chat_id,
                session.id,
                task_text,
                origin="telegram",
                message_count=len(getattr(session, "messages", [])),
            )
        except TaskConflict:
            await bot.send_message(chat_id, "⚠️ Эта сессия уже выполняет задачу.")
            return
        if isinstance(session, Session):
            fresh = Session.load(session.id)
            if (
                fresh is None
                or fresh.chat_id != chat_id
                or fresh.updated_at != session.updated_at
            ):
                status = "cancelled"
                await bot.send_message(chat_id, "Сессия изменилась. Повтори запрос.")
                return
        status_msg = await bot.send_message(chat_id, "⏺ Начинаю...")
        runner = _TaskRunner(
            bot,
            chat_id,
            status_msg.message_id,
            workspace=getattr(session, "workspace", ""),
        )

        if reasoning_override is not None:
            session.set_reasoning(reasoning_override, user_selected=False)

        if executor_state.codex_enabled():
            session.model_manual = True
        agent = AgentRuntime(
            session=session,
            registry=registry,
            events=runner.events(),
            yolo=session.yolo,
            journal_task=journal_task,
        )
        await agent.start()

        # Авто-продолжение: если агент упёрся в лимит итераций, но задача
        # не завершена — сами шлём «продолжи» до MAX_AUTO_CONTINUE раз.
        # После — показываем кнопку «▶️ Продолжить».
        auto_continue = (
            int(session.task_state.get("auto_continue", 0)) if continuation else 0
        )
        current_task = task_text
        current_images = images
        is_continuation = continuation

        while True:
            result = await agent.run(
                current_task,
                images=current_images,
                continuation=is_continuation,
            )
            status = "complete" if getattr(result, "completed", False) else "stopped"
            session.save()
            await runner.flush()

            # Watchdog уже сообщил через events.on_error — выходим
            if result.watchdog_triggered:
                return

            # Провайдер недоступен / бюджет исчерпан / нет прогресса —
            # events.on_error уже отправил текст, автопродолжение НЕ делаем
            # (иначе снова жжём токены на заведомо проблемной задаче).
            if result.provider_error:
                try:
                    guidance = (
                        "Задача сохранена. Если хочешь сменить тариф, открой /current "
                        "и выбери ⚡; default может стоить дороже. "
                        if result.tier_hint
                        else "Задача сохранена. "
                    )
                    await bot.send_message(
                        chat_id,
                        guidance + "Продолжить вручную:",
                        reply_markup=keyboards.continue_keyboard(
                            session.id, str(session.task_state.get("id", ""))
                        ),
                    )
                except Exception as e:
                    logger.warning("provider-error continue message failed: %s", e)
                return
            if (
                result.cost_limit_reached
                or result.no_progress
                or getattr(result, "token_limit_reached", False)
                or getattr(result, "time_limit_reached", False)
            ):
                return

            # Задача завершена в этой волне — показываем итог явно.
            # Проверяем раньше limit_reached: end_task() уже очистил
            # task_state, кнопка «Продолжить» была бы мёртвой.
            if getattr(result, "completed", False):
                try:
                    await bot.send_message(
                        chat_id,
                        f"✅ {loop_result_summary(result)}",
                        parse_mode="HTML",
                    )
                except Exception as e:
                    logger.warning("completion summary failed: %s", e)
                return

            if not getattr(result, "limit_reached", False):
                # Неизвестный исход без флагов — не выдаём его за успех.
                return

            # Лимит итераций: продолжаем автоматически только если эта волна
            # дала наблюдаемый результат; лимит сам по себе прогрессом не является.
            has_progress = (
                bool(getattr(result, "files_changed", False))
                or bool(getattr(result, "new_work_state_facts", False))
                or bool(getattr(result, "successful_checks", 0))
                or bool(
                    getattr(result, "new_files_read", 0)
                )  # Исследование — это прогресс!
            )
            if not has_progress:
                return

            # Лимит достигнут, но автопродолжений ещё есть
            if (
                not executor_state.codex_enabled()
                and auto_continue < config.MAX_AUTO_CONTINUE
            ):
                auto_continue += 1
                session.task_state["auto_continue"] = auto_continue
                session.save()
                logger.info(
                    "auto-continue %d/%d для сессии %s (итераций: %d)",
                    auto_continue,
                    config.MAX_AUTO_CONTINUE,
                    session.id,
                    result.iterations_used,
                )
                current_task = "продолжи"
                current_images = None  # фото только на первом круге
                is_continuation = True
                continue

            # Автопродолжения закончились — даём кнопку пользователю
            try:
                await bot.send_message(
                    chat_id,
                    f"⏸ Лимит итераций ({result.iterations_used}). "
                    f"Автопродолжений: {auto_continue}/{config.MAX_AUTO_CONTINUE}.\n\n"
                    f"Задача не завершена — нажми, чтобы продолжить.",
                    reply_markup=keyboards.continue_keyboard(
                        session.id, str(session.task_state.get("id", ""))
                    ),
                )
            except Exception as e:
                logger.warning("continue message failed: %s", e)
            return

    except asyncio.CancelledError:
        status = "cancelled"
        result = None
        session.end_task()
        with suppress(Exception):
            session.save()
        if not _shutting_down:
            with suppress(Exception):
                await bot.send_message(chat_id, "⏹ Отменено")
        raise
    except Exception as e:
        status = "error"
        result = None
        error = str(e)
        logger.exception("task failed")
        # Задача не должна оставаться «активной» после падения: иначе кнопка
        # «Продолжить» вводит в заблуждение и продолжает мёртвый task_state.
        with suppress(Exception):
            session.end_task()
            session.save()
        with suppress(Exception):
            await bot.send_message(chat_id, f"❌ Ошибка: {e}")
    finally:
        if runner is not None:
            try:
                await runner.finish()
            except Exception as e:
                logger.warning("runner.finish() failed: %s", e)
        if agent is not None:
            try:
                await agent.close()
            except Exception as e:
                logger.warning("AgentRuntime.close() failed: %s", e)
        try:
            if journal_task is not None:
                await journal_task.finish(status, result, error=error)
        except Exception:
            logger.exception("Agent task journal finalization failed")
        finally:
            _running.pop(chat_id, None)


@router.callback_query(F.data.startswith("cxapprove:"))
async def cb_native_approval(query: CallbackQuery) -> None:
    from agent_coder.telegram.codex_approval import resolve

    msg = query.message
    if (
        not isinstance(msg, Message)
        or msg.chat.type != "private"
        or query.from_user.id != msg.chat.id
    ):
        await query.answer("Недоступно")
        return
    if (query.data or "").count(":") == 2 and resolve(
        msg.chat.id, msg.message_id, query.data or ""
    ):
        await query.answer("Решение принято")
        await msg.edit_reply_markup(reply_markup=None)
    else:
        await query.answer("Запрос недоступен или истёк")
