"""«Задача под ключ» в Telegram: своя копия, работа агента, проверки, отчёт.

Пользователь пишет задачу как обычно. Если режим включён (/turnkey on),
бот сам делает копию проекта с веткой agent/<задача>, ставит зависимости,
запускает выбранного исполнителя, гоняет офлайн-проверки (до трёх попыток
исправления) и присылает отчёт с кнопками. Уточнения после отчёта идут в ту
же копию и ту же ветку. Push, слияние и перезапуск служб здесь не делаются.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from aiogram import Bot, F
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from agent_coder import task_pipeline as tp
from agent_coder.telegram import codex_runtime, executor_state

from .shared import _get_active_session, _running, router

logger = logging.getLogger(__name__)

TURNKEY_ENV = "AGENT_CODER_TURNKEY"
_enabled: dict[int, bool] = {}
_tasks: dict[str, tp.Prepared] = tp.load_tasks()
TURNKEY_HINT = (
    "\n\n[Режим «под ключ»: ты в отдельной копии проекта. После правок сам "
    "проверь их через agent_coder_check и сохрани через agent_coder_checkpoint "
    "(явный список файлов, короткое сообщение). Не публикуй и не сливай.]"
)


def enabled(chat_id: int) -> bool:
    return _enabled.get(chat_id, os.getenv(TURNKEY_ENV, "1") != "0")


_done: dict[str, tp.Prepared] = {}  # слитые задачи: кнопки «Обновить»/«Перезапустить»


def _buttons(items: list[tuple[str, str, str]]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=t, callback_data=f"tk:{a}:{slug}")]
        for t, a, slug in items
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def task_for(path: Path) -> tp.Prepared | None:
    for prepared in _tasks.values():
        if prepared.clone == path:
            return prepared
    return None


def _redact(text: str) -> str:
    from agent_coder.telegram.codex_monitor import redact

    return redact(text)


def report_keyboard(prepared: tp.Prepared, ok: bool) -> InlineKeyboardMarkup:
    row = []
    if ok:
        row.append(
            InlineKeyboardButton(
                text="📤 Опубликовать", callback_data=f"tk:publish:{prepared.slug}"
            )
        )
    row.append(
        InlineKeyboardButton(
            text="🗑 Отклонить", callback_data=f"tk:drop:{prepared.slug}"
        )
    )
    return InlineKeyboardMarkup(inline_keyboard=[row])


def summarize_checks(report: str, ok: bool) -> str:
    """Коротко для человека; полный вывод — только при неудаче."""
    if not ok:
        return _redact(report)[-1500:]
    import re

    lines = []
    passed = re.search(r"(\d+) passed", report)
    if passed:
        lines.append(f"Тесты: {passed.group(1)} прошли")
    if "ruff: ok" in report:
        lines.append("Проверка стиля (ruff): без замечаний")
    if report.startswith("⚠️"):
        lines.append(report)
    return "\n".join(lines) or "Проверки прошли"


def report_text(prepared: tp.Prepared, ok: bool, report: str) -> str:
    if ok:
        return (
            f"✅ Готово, проверки прошли.\n{summarize_checks(report, ok)}\n\n"
            f"Ветка: {prepared.branch}\n"
            "«Опубликовать» перенесёт результат в ветку review проекта."
        )
    return (
        "⚠️ Не удалось довести до зелёных проверок.\n\n"
        f"{summarize_checks(report, ok)}\n\n"
        "Напиши уточнение — продолжу в этой же копии."
    )


async def has_new_commits(prepared: tp.Prepared) -> bool:
    """Предпросмотр integrate: «Нет новых коммитов» означает, что сохранять нечего."""
    from agent_coder.codex.integration import integrate
    from agent_coder.workspace_lock import acquire

    lease = await acquire(prepared.source)
    try:
        await integrate(prepared.source, lease, [prepared.clone.name, prepared.review])
    except ValueError as exc:
        if "Нет новых коммитов" in str(exc):
            return False
        raise
    finally:
        lease.release()
    return True


async def _activate(chat_id: int, executor: str, clone: Path, task: str) -> str:
    """Новая сессия в копии; история исходной сессии не переносится."""
    if executor == "codex":
        manager = codex_runtime.manager()
        if clone not in manager.workspaces or not manager.can_write(clone):
            raise ValueError("Копия не разрешена Codex")
        session = await manager.create_session(codex_runtime.owner(chat_id), clone)
        executor_state.set_project(chat_id, clone)
        executor_state.set_codex_session(chat_id, session.id)
        return str(session.id)
    from .project_utils import _new_agent_session

    return str(_new_agent_session(chat_id, clone, title=task[:60]).id)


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


_QUESTION_START = (
    "посмотри",
    "проверь",
    "покажи",
    "объясни",
    "расскажи",
    "почему",
    "зачем",
    "что ",
    "как ",
    "где ",
    "когда ",
    "какие",
    "какой",
    "какая",
    "сколько",
    "найди",
    "есть ли",
    "статус",
    "логи",
    "проанализируй",
    "оцени",
)
_ACTION = (
    "исправ", "добав", "сделай", "реализ", "удали", "перепиш", "обнови",
    "создай", "почини", "поменя", "измени", "внедри", "напиши", "закоммит",
    "рефактор", "переименуй", "подключи", "настрой", "убери", "перенеси",
)  # fmt: skip


_COPY_REQUEST = (
    "под ключ", "в отдельной копии", "в копии проекта", "отдельной копией",
    "в отдельной ветке", "в новой ветке", "изолированно", "через pull request",
    "через пулл", "через pr", "через пр ",
)  # fmt: skip


def wants_copy(task: str) -> bool:
    """Явная просьба делать задачу в отдельной копии (режим «под ключ»)."""
    text = " ".join(task.lower().split()) + " "
    return any(marker in text for marker in _COPY_REQUEST)


_DIRECT_REQUEST = (
    "прямо в проекте", "без копии", "в основной папке", "в основном репозитории",
)  # fmt: skip


def direct_request(task: str) -> bool:
    """Явная просьба работать в основной папке даже у боевого проекта."""
    text = " ".join(task.lower().split())
    return any(marker in text for marker in _DIRECT_REQUEST)


def is_production(path: Path) -> bool:
    """У проекта есть служба (карта botproject). Неизвестная карта — не боевой."""
    from agent_coder.isolated_tests import _services_map

    services = _services_map()
    return (
        "--" not in path.name and services is not None and bool(services.get(path.name))
    )


def commits_ahead(path: Path) -> int:
    """Сколько локальных коммитов не отправлено (0, если нет upstream)."""
    import subprocess  # nosec B404

    result = subprocess.run(  # nosec B603 B607 - fixed argv, owner project
        ["git", "-c", "core.hooksPath=/dev/null", "rev-list", "--count", "@{u}..HEAD"],
        cwd=path,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(Path.home()),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        check=False,
        timeout=20,
        capture_output=True,
        text=True,
    )
    return (
        int(result.stdout.strip())
        if result.returncode == 0 and result.stdout.strip().isdigit()
        else 0
    )


async def _offer_push_after(bot: Bot, chat_id: int, path: Path, before: int) -> None:
    """После обычной задачи: появились новые коммиты — предложить push кнопкой."""
    import contextlib

    await asyncio.sleep(1)
    job = _running.get(chat_id)
    if job is not None:
        with contextlib.suppress(BaseException):
            await asyncio.shield(job)
    after = await asyncio.to_thread(commits_ahead, path)
    if after > before:
        await bot.send_message(
            chat_id,
            f"📦 В {path.name} неотправленных коммитов: {after}.",
            reply_markup=_buttons([("📤 Отправить на GitHub", "push", "-")]),
            parse_mode=None,
        )


def is_question(task: str) -> bool:
    """Вопрос о проекте (Ask), а не задача на изменения (Code)."""
    text = " ".join(task.lower().split())
    if any(verb in text for verb in _ACTION):
        return False
    return text.endswith("?") or text.startswith(_QUESTION_START)


def snapshot(clone: Path) -> dict[str, tuple[int, int]]:
    """Отпечаток рабочего дерева копии без .git, .venv и кэшей."""
    skip = {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
    state: dict[str, tuple[int, int]] = {}
    for path in clone.rglob("*"):
        rel = path.relative_to(clone)
        if skip.intersection(rel.parts) or not path.is_file() or path.is_symlink():
            continue
        info = path.stat()
        state[str(rel)] = (info.st_size, info.st_mtime_ns)
    return state


def discard(prepared: tp.Prepared) -> None:
    """Снять разрешение и удалить копию, созданную этой задачей."""
    import shutil

    from agent_coder.autonomy_grants import revoke

    revoke(prepared.clone)
    _tasks.pop(prepared.slug, None)
    tp.save_tasks(_tasks)
    if (
        prepared.clone != prepared.source
        and prepared.clone.parent == prepared.source.parent
        and "--" in prepared.clone.name
    ):
        shutil.rmtree(prepared.clone, ignore_errors=True)


async def run(
    bot: Bot,
    chat_id: int,
    task: str,
    request: str,
    *,
    source: Path | None = None,
    prepared: tp.Prepared | None = None,
) -> None:
    executor = executor_state.get_executor(chat_id)
    try:
        if prepared is None:
            assert source is not None
            await bot.send_message(chat_id, "🧰 Готовлю отдельную копию проекта…")
            prepared = await tp.prepare(source, task)
            await bot.send_message(
                chat_id,
                f"📂 Копия: {prepared.clone.name}\n🌿 Ветка: {prepared.branch}\n"
                "⏳ Ставлю зависимости…",
            )
            await bot.send_message(chat_id, "✅ " + await tp.setup(prepared))
            await _activate(chat_id, executor, prepared.clone, task)
            _tasks[prepared.slug] = prepared
            tp.save_tasks(_tasks)

        prompt = task + TURNKEY_HINT
        ok, report = False, ""
        for attempt in range(tp.MAX_FIX_ATTEMPTS + 1):
            before = await asyncio.to_thread(snapshot, prepared.clone)
            await _execute(
                bot, chat_id, executor, prepared, prompt, f"{request}-{attempt}"
            )
            edited = await asyncio.to_thread(snapshot, prepared.clone) != before
            committed = await has_new_commits(prepared)
            if attempt == 0 and not edited and not committed:
                # Ответ без изменений кода: не требуем коммит, копия не нужна.
                await asyncio.to_thread(discard, prepared)
                await bot.send_message(
                    chat_id,
                    "💬 Ответ без изменений в коде. Копия удалена.",
                    parse_mode=None,
                )
                return
            ok, report = await tp.verify(prepared)
            if not ok:
                prompt = (
                    "Офлайн-проверки не прошли. Исправь причину и сохрани изменения "
                    "через agent_coder_checkpoint.\n\n" + report[-3000:]
                )
                continue
            if not await has_new_commits(prepared):
                ok, report = False, "Изменения не сохранены в коммит."
                prompt = (
                    "Ты изменил файлы, но не сохранил их. Сохрани через "
                    "agent_coder_checkpoint: явный список файлов и короткое сообщение."
                )
                continue
            break
        await bot.send_message(
            chat_id,
            report_text(prepared, ok, report),
            reply_markup=report_keyboard(prepared, ok),
            parse_mode=None,
        )
    except asyncio.CancelledError:
        await bot.send_message(chat_id, "⏹ Задача под ключ остановлена.")
        raise
    except Exception as exc:
        logger.warning("Turnkey task failed", exc_info=True)
        await bot.send_message(
            chat_id,
            f"❌ Задача под ключ остановлена: {_redact(str(exc))[:800]}",
            parse_mode=None,
        )


async def maybe_start(bot: Bot, message: Message, task: str) -> bool:
    """True, если задачу взял конвейер; False — обычный запуск."""
    chat_id = message.chat.id
    if not enabled(chat_id) or not task.strip():
        return False
    if task.lstrip().startswith("/"):
        return False  # команды бота — никогда не в копию
    if is_question(task):
        return False  # вопрос — в самом проекте, как раньше
    if not wants_copy(task):
        project = executor_state.get_project(chat_id)
        if project is None:
            return False
        path = Path(project).resolve()
        if task_for(path) is None and (direct_request(task) or not is_production(path)):
            if "--" not in path.name:
                before = await asyncio.to_thread(commits_ahead, path)
                asyncio.create_task(_offer_push_after(bot, chat_id, path, before))
            return False  # проект в разработке или явная просьба — прямо в папке
    project = executor_state.get_project(chat_id)
    if project is None:
        return False
    project = Path(project).resolve()
    prepared = task_for(project)
    if prepared is None:
        if tp.is_excluded(project):
            await message.answer(
                f"ℹ️ {project.name} исключён из режима «под ключ», выполняю как обычно."
            )
            return False
        if "--" in project.name:
            return False  # копия из прошлого запуска бота: обычная работа в ней
    running = _running.get(chat_id)
    if running and not running.done():
        await message.answer("⚠️ Другая задача уже выполняется. /cancel чтобы прервать.")
        return True
    job = asyncio.create_task(
        run(
            bot,
            chat_id,
            task,
            str(message.message_id),
            source=project,
            prepared=prepared,
        )
    )
    _running[chat_id] = job
    if executor_state.get_executor(chat_id) == "codex":
        codex_runtime.jobs.add(job)
        job.add_done_callback(codex_runtime.jobs.discard)
    return True


@router.callback_query(F.data.startswith("tk:"))
async def cb_turnkey(query: CallbackQuery) -> None:
    _, action, slug = (query.data or "").split(":", 2)
    if action == "push":
        await query.answer()
        if query.message is not None:
            from agent_coder.telegram.git_operations import prompt_operation

            await prompt_operation(
                query.message.model_copy(update={"text": "/push"}), "push"
            )
        return
    prepared = _tasks.get(slug) or _done.get(slug)
    await query.answer()
    if query.message is None:
        return
    if prepared is None:
        await query.message.answer(
            "Задача не найдена (бот перезапускался?). Работай в копии вручную."
        )
        return
    try:
        if action == "publish":
            result = await tp.publish_review(prepared)
            await query.message.answer("📤 " + _redact(result)[:1500], parse_mode=None)
            try:
                url = await tp.push_review(prepared)
                pr = await tp.open_pull_request(prepared, url)
            except Exception as exc:
                await query.message.answer(
                    "ℹ️ Ветка review сохранена локально, на GitHub не отправлена: "
                    + _redact(str(exc))[:500],
                    parse_mode=None,
                )
            else:
                await query.message.answer(
                    f"🔀 Pull request открыт: {pr}\n"
                    "На GitHub запущен CI. Когда он станет зелёным — жми «Слить».",
                    reply_markup=_buttons([("🔀 Слить", "merge", slug)]),
                    parse_mode=None,
                )
        elif action == "drop":
            await asyncio.to_thread(discard, prepared)
            await query.message.answer("🗑 Отклонено. Копия удалена.", parse_mode=None)
        elif action == "merge":
            url = await tp.merge_pull_request(prepared)
            await asyncio.to_thread(discard, prepared)
            _done[slug] = prepared
            await query.message.answer(
                f"✅ Слито на GitHub: {url}\nКопия удалена.",
                reply_markup=_buttons(
                    [("⬇️ Обновить проект на сервере", "update", slug)]
                ),
                parse_mode=None,
            )
        elif action == "update":
            head = await asyncio.to_thread(tp.update_project, prepared.source)
            services = tp.project_services(prepared.source)
            await query.message.answer(
                f"⬇️ {prepared.source.name} обновлён: {head}",
                reply_markup=_buttons(
                    [
                        (f"🔄 Перезапустить {n}", f"restart.{i}", slug)
                        for i, n in enumerate(services)
                    ]
                )
                if services
                else None,
                parse_mode=None,
            )
        elif action.startswith("restart."):
            services = tp.project_services(prepared.source)
            index = action.removeprefix("restart.")
            if not index.isdigit() or int(index) >= len(services):
                raise ValueError("Служба не относится к проекту")
            name = services[int(index)]
            await query.message.answer(f"🔄 Перезапускаю {name}…", parse_mode=None)
            await asyncio.to_thread(tp.restart_service, name)
            await query.message.answer(f"✅ {name} перезапущена", parse_mode=None)
    except Exception as exc:
        await query.message.answer(f"❌ {_redact(str(exc))[:800]}", parse_mode=None)
