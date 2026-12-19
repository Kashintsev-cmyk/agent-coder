"""Утилиты проектов: создание, валидация имени, сессия.

Используется из /new, /clone, /ghnew и gh_offer-callback'ов.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict
from pathlib import Path

from aiogram.types import Message

from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.scaffold import OPTIONS, ProjectProfile, scaffold_project
from agent_coder.standard import bots_dir
from agent_coder.telegram import codex_menu, executor_state, keyboards
from agent_coder.telegram import state as tg_state

logger = logging.getLogger(__name__)


# Директория по умолчанию для новых проектов
# Единый источник — standard.paths.bots_dir() (env AGENT_CODER_BOTS_DIR)
_PROJECTS_DEFAULT_DIR: Path = bots_dir()
# Валидация имени: буква/цифра, затем любые [a-zA-Z0-9_.-], до 40 символов
_PROJECT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}$")


def _workspace_allowed(path: Path) -> tuple[bool, str]:
    """Проверить, разрешено ли открывать ACT-сессию в path.

    Разрешено только под config.TELEGRAM_PROJECTS_DIRS (env
    TELEGRAM_PROJECTS_DIRS, default ~/projects,~/bots).
    Ограничение на собственный репозиторий agent-coder снято: путь разрешён,
    если он лежит под одним из корней TELEGRAM_PROJECTS_DIRS.
    """
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False, "Каталог недоступен"
    for root in config.TELEGRAM_PROJECTS_DIRS:
        try:
            resolved.relative_to(root.resolve())
            return True, ""
        except (ValueError, OSError, RuntimeError):
            continue
    allowed = ", ".join(str(r) for r in config.TELEGRAM_PROJECTS_DIRS)
    return False, f"вне разрешённых корней ({allowed})"


def _validate_project_name(name: str) -> str | None:
    """Вернуть текст ошибки или None, если имя валидно."""
    if not name:
        return "пустое имя"
    if not _PROJECT_NAME_RE.match(name):
        return (
            "недопустимое имя (буквы/цифры/подчёркивания/дефисы/точки, "
            "до 40 символов, не начинается с точки или дефиса)"
        )
    return None


def _parse_project(text: str) -> tuple[str, str]:
    """Pack choices into Telegram's 64-byte callback limit."""
    name, *args = text.split()
    if err := _validate_project_name(name):
        raise ValueError(err)
    kwargs = {}
    for arg in args:
        key, _, value = arg.partition("=")
        if key not in OPTIONS or key in kwargs:
            raise ValueError("Используй key=value: " + ", ".join(OPTIONS))
        kwargs[key] = value
    profile = ProjectProfile(**kwargs)
    code = "".join(
        str(OPTIONS[key].index(value)) for key, value in asdict(profile).items()
    )
    return name, f"{name}:{code}" if args else name


def _unpack_project(data: str) -> tuple[str, ProjectProfile]:
    name, _, code = data.partition(":")
    if not code:
        return name, ProjectProfile()
    try:
        return name, ProjectProfile(
            **{
                key: choices[int(index)]
                for (key, choices), index in zip(OPTIONS.items(), code, strict=True)
            }
        )
    except (IndexError, ValueError) as exc:
        raise ValueError("Неверный профиль") from exc


async def _create_project_on_disk(
    name: str, profile: ProjectProfile | None = None
) -> Path:
    target = _PROJECTS_DEFAULT_DIR / name
    report = await asyncio.to_thread(
        scaffold_project, name, workspace=_PROJECTS_DEFAULT_DIR, profile=profile
    )
    if "error" in report:
        if report["error"] == "target_not_empty":
            raise FileExistsError(f"уже существует: {target}")
        raise RuntimeError(f"scaffold {name}: {report['error']} ({report['path']})")
    return target


async def _create_session(
    chat_id: int,
    message: Message,
    path_str: str,
    *,
    title: str | None = None,
    edit: bool = False,
) -> None:
    """Создать сессию в указанной директории.

    title — заголовок (по умолчанию "Новая сессия в <dir>").
    """
    workspace = Path(path_str).resolve()
    if not workspace.is_dir():
        await message.answer(
            f"❌ Директория не найдена: <code>{workspace}</code>", parse_mode="HTML"
        )
        return

    if executor_state.get_executor(chat_id) == "codex":
        from agent_coder.telegram import codex_runtime as rt
        from agent_coder.telegram import control_menu

        if message.chat.type != "private" or chat_id != config.TELEGRAM_USER_ID:
            await message.answer("Недоступно.")
            return
        if not rt.available():
            await message.answer("Codex недоступен.")
            return
        if rt.busy(chat_id) or control_menu.agent_running(chat_id):
            await message.answer("Сначала заверши текущую задачу.")
            return
        if (
            not _workspace_allowed(workspace)[0]
            or workspace not in rt.manager().workspaces
        ):
            await message.answer("Директория вне доступных проектов.")
            return

        await rt.select_session(chat_id, workspace)
        executor_state.set_project(chat_id, workspace)

        if edit:
            await control_menu.navigate(message, "home")
        else:
            async with codex_menu.lock:
                await codex_menu.show(
                    message,
                    *await control_menu.screen(chat_id, "home"),
                    reopen=True,
                    route="home",
                )
        return

    if not _workspace_allowed(workspace)[0]:
        await message.answer("Директория вне разрешённых проектов.")
        return
    session = _new_agent_session(chat_id, workspace, title=title)
    if chat_id == config.TELEGRAM_USER_ID and message.chat.type == "private":
        from agent_coder.telegram import control_menu

        if edit:
            await control_menu.navigate(message, "home")
        else:
            async with codex_menu.lock:
                await codex_menu.show(
                    message,
                    *await control_menu.screen(chat_id, "home"),
                    reopen=True,
                    route="home",
                )
        return

    send = message.edit_text if edit else message.answer
    await send(
        f"✅ Сессия создана: <b>{session.title}</b>\n"
        f"   <code>{session.id}</code> · модель: {session.model}\n\n"
        f"Отправь задачу текстом.",
        reply_markup=keyboards.session_menu_keyboard(session),
        parse_mode="HTML",
    )


def _new_agent_session(
    chat_id: int, workspace: Path, *, title: str | None = None
) -> Session:
    """Create and select an Agent Coder session without sending a message."""
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir() or not _workspace_allowed(workspace)[0]:
        raise ValueError("Workspace not allowed")
    # По умолчанию используем DEFAULT_MODEL_ID.
    # Рекомендация действует только при включённом роутере.
    initial_model = config.DEFAULT_MODEL_ID
    if config.MODEL_ROUTER_ENABLED and not executor_state.codex_enabled():
        initial_model = config.RECOMMENDED_MODEL_ID
    from agent_coder.llm.providers import default_model

    provider_model = default_model(executor_state.get_executor(chat_id))
    if executor_state.get_executor(chat_id) != "agent" and not provider_model:
        raise ValueError("Нет настроенной модели исполнителя")
    if provider_model:
        initial_model = provider_model
    session = Session.new(
        workspace=str(workspace),
        model_manual=provider_model is not None,
        model=initial_model,
        project=workspace.name,
        chat_id=chat_id,
    )
    session.title = title or f"Новая сессия в {workspace.name}"
    session.save()
    tg_state.set_active_session(chat_id, session.id)
    executor_state.set_project(chat_id, workspace)
    return session
