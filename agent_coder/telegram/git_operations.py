"""Owner-confirmed project operations for both executors."""

import asyncio
import json
import os
import shlex
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.autonomy_grants import grant_new_clone, revoke
from agent_coder.codex.git_operations import operation, stage_digest
from agent_coder.codex.integration import integrate, sibling
from agent_coder.codex.profiles import homes
from agent_coder.config import config
from agent_coder.isolated_tests import check_allowed, run_suite, validate_workspace
from agent_coder.scaffold import bootstrap_project
from agent_coder.telegram import codex_menu, control_menu
from agent_coder.telegram import codex_runtime as rt
from agent_coder.telegram import executor_state as state
from agent_coder.telegram.codex_monitor import redact
from agent_coder.workspace_lock import acquire, directory_key


@dataclass(frozen=True)
class Selection:
    executor: str
    id: str
    workspace: Path


def write_allowed(path: Path) -> bool:
    roots = {p.resolve() for p in config.TELEGRAM_PROJECTS_DIRS}
    writable = {
        Path(p).resolve()
        for p in os.getenv("TELEGRAM_CODEX_WRITE_WORKSPACES", "").split(os.pathsep)
        if p and Path(p).is_absolute()
    }
    protected = {
        config.SESSIONS_DIR.resolve(),
        *homes(os.getenv("TELEGRAM_CODEX_PROFILES", "{}")).values(),
    }
    return (
        path.parent in roots
        and not path.name.startswith(".")
        and any(path.is_relative_to(root) for root in writable)
        and not any(path.is_relative_to(p) or p.is_relative_to(path) for p in protected)
    )


async def selected(message) -> Selection:
    chat = message.chat.id
    rt.owner(chat)

    if message.chat.type != "private":
        raise ValueError("Команда доступна только в личном чате")

    if rt.busy(chat) or control_menu.agent_running(chat):
        raise ValueError("Сначала заверши текущие задачи")

    executor = state.get_executor(chat)

    if executor == "codex":
        if not rt.available():
            raise ValueError("Codex недоступен")
        session = await codex_menu.active_session(chat)
        if session is None or session.status.value != "ready":
            raise ValueError("Выбери готовую сессию")
        if not rt.manager().writing(session.id):
            raise ValueError("Необходим Workspace-write")
    elif executor != "codex":
        session = control_menu.agent_session(chat)
        if session is None:
            raise ValueError("Выбери проект и сессию")
    else:
        raise ValueError("Неизвестный исполнитель")

    workspace = Path(session.workspace).resolve(strict=True)
    if not write_allowed(workspace):
        raise ValueError("Проект вне области разрешённой записи")

    return Selection(executor, session.id, workspace)


def check_target(session, kind, args):
    if kind == "integrate":
        if len(args) != 2:
            raise ValueError("Формат: /integrate <имя-копии> <имя-review>")
        clone = sibling(session.workspace, args[0])
        if not write_allowed(clone):
            raise ValueError("Копия вне разрешённых проектов")
        if rt.available() and not rt.manager().can_write(clone):
            raise ValueError("Копия защищена политикой записи")
    if kind in {"worktree", "isolate"}:
        if len(args) != 2:
            raise ValueError(f"Формат: /{kind} <имя> <ветка>")
        target = session.workspace.parent / args[0]
        if not write_allowed(target.resolve()):
            raise ValueError("Новый каталог вне разрешённых проектов")
        if rt.available() and not rt.manager()._write_allowed(target.resolve()):
            raise ValueError("Каталог защищён политикой записи")


async def run_operation(session, lease, kind, args, *, expected=None):
    if kind == "integrate":
        return await integrate(session.workspace, lease, args, expected=expected)

    if kind == "test":
        if len(args) != 1 or args[0] not in {"preflight", "pytest", "ruff"}:
            raise ValueError("Формат: /test preflight|pytest|ruff")
        check = args[0]
        lease.checked_cwd(session.workspace)
        await asyncio.to_thread(validate_workspace, session.workspace)
        fingerprint = await asyncio.to_thread(
            stage_digest,
            session.workspace,
            ["pyproject.toml", "uv.lock", "pytest.ini", "setup.cfg", "tox.ini"],
        )
        if expected is None:
            return fingerprint, (
                f"Изолированная проверка: {check}\n"
                "Текущие файлы выбранного проекта, только чтение; "
                "без внешней сети, HOME хоста и Git metadata. "
                "Сначала preflight. Только для доверенного проекта."
            )
        if expected != fingerprint:
            raise ValueError("Конфигурация тестов изменилась. Повтори /test")
        ok, output = await run_suite(session.workspace, lease, check)
        return fingerprint, ("✅ " if ok else "❌ ") + output[-2800:]

    if kind != "bootstrap":
        return await operation(session.workspace, lease, kind, args, expected=expected)

    if args:
        raise ValueError("Используй /bootstrap без аргументов")

    path = session.workspace
    lease.checked_cwd(path)

    if not (path / "pyproject.toml").is_file():
        raise ValueError("В проекте нет pyproject.toml")

    fingerprint = await asyncio.to_thread(
        stage_digest,
        path,
        [
            "pyproject.toml",
            "uv.lock",
            "uv.toml",
            ".python-version",
            "tests/test_smoke.py",
        ],
    )

    if expected is None:
        return fingerprint, (
            "Подготовить окружение проекта:\n"
            "• создать uv.lock при отсутствии\n"
            "• установить зависимости в .venv\n"
            "• проверить зависимости и выполнить smoke-тест\n\n"
            "Только для доверенного проекта: установка и тесты "
            "могут использовать сеть и запускать код от имени botuser."
        )

    if fingerprint != expected:
        raise ValueError("Файлы проекта изменились. Повтори /bootstrap")

    job = asyncio.create_task(
        asyncio.to_thread(bootstrap_project, path, workspace=path.parent)
    )
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        while not job.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(job)
        job.result()
        raise

    return fingerprint, "✅ Окружение готово: зависимости и smoke-тест проверены."


async def prompt_operation(message, kind):
    try:
        session = await selected(message)
        text = (message.text or "").partition(" ")[2].strip()
        args = [text] if kind == "commit" else shlex.split(text)
        check_target(session, kind, args)

        lease = await acquire(session.workspace)
        try:
            fingerprint, preview = await run_operation(session, lease, kind, args)
        finally:
            lease.release()

        preview = redact(preview)
        if len(preview) > 2500:
            raise ValueError("Слишком много файлов для подтверждения")

        payload = json.dumps(
            [
                session.executor,
                session.id,
                str(session.workspace),
                kind,
                args,
                fingerprint,
            ],
            ensure_ascii=False,
        )

        await codex_menu.open_panel(
            message,
            f"Подтвердить операцию?\n"
            f"📂 <code>{escape(str(session.workspace))}</code>\n\n"
            f"<pre>{escape(preview)}</pre>",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Выполнить",
                            callback_data="ui:gitop:" + payload,
                        ),
                        InlineKeyboardButton(text="Отмена", callback_data="ui:git"),
                    ]
                ]
            ),
            parse_mode="HTML",
        )
    except (OSError, RuntimeError, ValueError) as exc:
        await message.answer(redact(str(exc))[:3000], parse_mode=None)


async def autonomy_status(message):
    try:
        session = await selected(message)
        arg = (message.text or "").partition(" ")[2].strip()
        if arg not in {"", "off"}:
            raise ValueError("Формат: /autonomy или /autonomy off")
        lease = await acquire(session.workspace)
        try:
            if await selected(message) != session:
                raise ValueError("Проект или исполнитель изменился")
            if arg == "off":
                revoke(session.workspace)
            enabled = check_allowed(session.workspace, True)
        finally:
            lease.release()
        text = "Автономные операции: " + ("разрешены" if enabled else "выключены")
        if arg == "off" and enabled:
            text += "\nПуть явно разрешён оператором в окружении службы."
        await message.answer(text, parse_mode=None)
    except (OSError, RuntimeError, ValueError) as exc:
        await message.answer(redact(str(exc))[:3000], parse_mode=None)


async def activate_clone(
    message, requested: Selection, target: Path, identity: tuple[str, str]
) -> str:
    """Select a NEW session, without reusing the source thread or history."""
    if await selected(message) != requested or not write_allowed(target):
        raise ValueError("Выбор изменился")
    chat = message.chat.id
    lease = await acquire(target)
    try:
        lease.checked_cwd(target)
        if (directory_key(target), directory_key(target / ".git")) != identity:
            raise ValueError("Новая копия изменилась")
        if requested.executor == "codex":
            manager = rt.manager()
            if target not in manager.workspaces or not manager.can_write(target):
                raise ValueError("Копия не разрешена Codex")
            session = await manager.create_session(rt.owner(chat), target)
            if await selected(message) != requested:
                raise ValueError("Выбор изменился при создании сессии")
            lease.checked_cwd(target)
            if (directory_key(target), directory_key(target / ".git")) != identity:
                raise ValueError("Новая копия изменилась")
            # Grant only the verified NEW clone; no network/write policy changes.
            grant_new_clone(target)
            state.set_project(chat, target)
            state.set_codex_session(chat, session.id)
        else:
            grant_new_clone(target)
            from agent_coder.telegram.handlers.project_utils import _new_agent_session

            _new_agent_session(chat, target)
    finally:
        lease.release()
    return "home"


async def confirm_operation(message, action):
    executor, sid, workspace, kind, args, fingerprint = json.loads(
        action.removeprefix("gitop:")
    )
    requested = Selection(executor, sid, Path(workspace))
    session = await selected(message)

    if session != requested:
        raise ValueError("Проект или исполнитель изменился")

    check_target(session, kind, args)

    lease = await acquire(session.workspace)
    try:
        if await selected(message) != requested:
            raise ValueError("Проект или исполнитель изменился")

        _, result = await run_operation(
            session, lease, kind, args, expected=fingerprint
        )
        route = "git"
        if kind == "isolate":
            target = session.workspace.parent / args[0]
            try:
                identity = (directory_key(target), directory_key(target / ".git"))
                route = await activate_clone(message, requested, target, identity)
                result += (
                    "\n\n✅ Новая сессия выбрана. Далее /bootstrap и /test preflight."
                )
            except (OSError, RuntimeError, ValueError):
                result += (
                    "\n\nКопия создана, но переключение/выдача разрешения не завершено. "
                    "Выбери копию в /projects; проверь /autonomy."
                )
    finally:
        lease.release()

    await message.answer(redact(result)[:3000], parse_mode=None)
    return route
