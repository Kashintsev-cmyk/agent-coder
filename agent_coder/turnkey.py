"""Ядро «задачи под ключ»: общее для Telegram и веба, без aiogram и aiohttp.

Интерфейсы только переводят: сообщение пользователя → ``route``/``run``,
нажатие кнопки → ``act``, а ``Reply`` и ``Ui.status`` → свои сообщения.
Исполнитель (Agent Coder или Codex) подключается через ``OpenTurn``:
интерфейс знает, как запустить ход в своей сессии, ядро — что делать между
ходами (копия, подготовка, проверки, повторы, отчёт, публикация).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess  # nosec B404
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from agent_coder import task_pipeline as tp
from agent_coder.log_safety import mask_secrets

logger = logging.getLogger(__name__)

TURNKEY_ENV = "AGENT_CODER_TURNKEY"
TURNKEY_HINT = (
    "\n\n[Режим «под ключ»: ты в отдельной копии проекта. После правок сам "
    "проверь их через agent_coder_check и сохрани через agent_coder_checkpoint "
    "(явный список файлов, короткое сообщение). Не публикуй и не сливай.]"
)
FIX_PROMPT = (
    "Офлайн-проверки не прошли. Исправь причину и сохрани изменения "
    "через agent_coder_checkpoint.\n\n"
)
SAVE_PROMPT = (
    "Ты изменил файлы, но не сохранил их. Сохрани через "
    "agent_coder_checkpoint: явный список файлов и короткое сообщение."
)
NO_CHANGES = "💬 Ответ без изменений в коде. Копия удалена."

# --- Ответы ядра -------------------------------------------------------------


@dataclass(frozen=True)
class Button:
    text: str
    action: str


@dataclass
class Reply:
    """Сообщение пользователю: текст и кнопки действий над задачей ``slug``."""

    text: str
    slug: str = ""
    buttons: list[Button] = field(default_factory=list)


def to_json(reply: Reply) -> dict[str, object]:
    """Формат события/ответа веба: {"text", "slug", "buttons": [[текст, действие]]}."""
    return {
        "text": redact(reply.text),
        "slug": reply.slug or "-",
        "buttons": [[b.text, b.action] for b in reply.buttons],
    }


class Ui(Protocol):
    async def status(self, text: str) -> None: ...


Turn = Callable[[str, int], Awaitable[None]]  # (промпт, номер попытки)
OpenTurn = Callable[[tp.Prepared, bool], Awaitable[Turn]]  # (задача, новая копия?)


def redact(text: str) -> str:
    return mask_secrets(str(text))


# --- Реестр задач --------------------------------------------------------------

_tasks: dict[str, tp.Prepared] = tp.load_tasks()
_done: dict[str, tp.Prepared] = {}  # слитые: кнопки «Обновить»/«Перезапустить»


def enabled() -> bool:
    return os.getenv(TURNKEY_ENV, "1") != "0"


def task_for(path: Path) -> tp.Prepared | None:
    for prepared in _tasks.values():
        if prepared.clone == path:
            return prepared
    return None


def lookup(slug: str) -> tp.Prepared | None:
    """Задача по slug; файл перечитывается (веб мог работать в другом процессе)."""
    found = _tasks.get(slug) or _done.get(slug)
    if found is None:
        _tasks.update({k: v for k, v in tp.load_tasks().items() if k not in _tasks})
        found = _tasks.get(slug)
    return found


def remember(prepared: tp.Prepared) -> None:
    _tasks[prepared.slug] = prepared
    tp.save_tasks(_tasks)


def discard(prepared: tp.Prepared) -> None:
    """Снять разрешение и удалить копию, созданную этой задачей."""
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


# --- Маршрутизация -----------------------------------------------------------

_QUESTION_START = (
    "посмотри", "проверь", "покажи", "объясни", "расскажи", "почему", "зачем",
    "что ", "как ", "где ", "когда ", "какие", "какой", "какая", "сколько",
    "найди", "есть ли", "статус", "логи", "проанализируй", "оцени",
)  # fmt: skip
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
_DIRECT_REQUEST = (
    "прямо в проекте", "без копии", "в основной папке", "в основном репозитории",
)  # fmt: skip


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def is_question(task: str) -> bool:
    """Вопрос о проекте (Ask), а не задача на изменения (Code)."""
    text = _norm(task)
    if any(verb in text for verb in _ACTION):
        return False
    return text.endswith("?") or text.startswith(_QUESTION_START)


def wants_copy(task: str) -> bool:
    """Явная просьба делать задачу в отдельной копии (режим «под ключ»)."""
    text = _norm(task) + " "
    return any(marker in text for marker in _COPY_REQUEST)


def direct_request(task: str) -> bool:
    """Явная просьба работать в основной папке."""
    text = _norm(task)
    return any(marker in text for marker in _DIRECT_REQUEST)


def is_production(path: Path) -> bool:
    """У проекта есть служба (карта botproject). Неизвестная карта — не боевой."""
    from agent_coder.isolated_tests import _services_map

    services = _services_map()
    return (
        "--" not in path.name and services is not None and bool(services.get(path.name))
    )


@dataclass(frozen=True)
class Route:
    mode: Literal["direct", "copy", "followup"]
    prepared: tp.Prepared | None = None
    notice: str = ""


def route(task: str, workspace: Path | str | None) -> Route:
    """Куда идёт задача: прямо в проект, в новую копию или в копию прошлой задачи."""
    direct = Route("direct")
    if not enabled() or not task.strip() or workspace is None:
        return direct
    if task.lstrip().startswith("/") or is_question(task):
        return direct  # команды и вопросы — всегда в самом проекте
    path = Path(workspace).resolve()
    prepared = task_for(path)
    if prepared is not None:
        return Route("followup", prepared)  # уточнение — в ту же копию и ветку
    if not wants_copy(task) or "--" in path.name:
        return direct
    if tp.is_excluded(path):
        return Route(
            "direct",
            notice=f"ℹ️ {path.name} исключён из режима «под ключ», выполняю как обычно.",
        )
    return Route("copy")


# --- Конвейер ------------------------------------------------------------------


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


def summarize_checks(report: str, ok: bool) -> str:
    """Коротко для человека; полный вывод — только при неудаче."""
    if not ok:
        return redact(report)[-1500:]
    lines = []
    passed = re.search(r"(\d+) passed", report)
    if passed:
        lines.append(f"Тесты: {passed.group(1)} прошли")
    if "ruff: ok" in report:
        lines.append("Проверка стиля (ruff): без замечаний")
    if report.startswith("⚠️"):
        lines.append(report)
    return "\n".join(lines) or "Проверки прошли"


def report(prepared: tp.Prepared, ok: bool, checks: str) -> Reply:
    if ok:
        text = (
            f"✅ Готово, проверки прошли.\n{summarize_checks(checks, ok)}\n\n"
            f"Ветка: {prepared.branch}\n"
            "«Опубликовать» перенесёт результат в ветку review проекта."
        )
        buttons = [Button("📤 Опубликовать", "publish")]
    else:
        text = (
            "⚠️ Не удалось довести до зелёных проверок.\n\n"
            f"{summarize_checks(checks, ok)}\n\n"
            "Напиши уточнение — продолжу в этой же копии."
        )
        buttons = []
    buttons.append(Button("🗑 Отклонить", "drop"))
    return Reply(text, prepared.slug, buttons)


async def run(
    task: str,
    decision: Route,
    *,
    source: Path,
    ui: Ui,
    open_turn: OpenTurn,
) -> Reply:
    """Копия → ходы исполнителя → проверки (до трёх исправлений) → отчёт.

    Ошибки и отмена пробрасываются: интерфейс сам решает, как их показать.
    """
    prepared = decision.prepared
    new = prepared is None
    if prepared is None:
        await ui.status("🧰 Готовлю отдельную копию проекта…")
        prepared = await tp.prepare(source, task)
        await ui.status(
            f"📂 Копия: {prepared.clone.name}\n🌿 Ветка: {prepared.branch}\n"
            "⏳ Ставлю зависимости…"
        )
        await ui.status("✅ " + await tp.setup(prepared))
    turn = await open_turn(prepared, new)
    if new:
        remember(prepared)

    prompt = task + TURNKEY_HINT
    ok, checks = False, ""
    for attempt in range(tp.MAX_FIX_ATTEMPTS + 1):
        if attempt:
            await ui.status(f"🔧 Исправляю: попытка {attempt} из {tp.MAX_FIX_ATTEMPTS}")
        before = await asyncio.to_thread(snapshot, prepared.clone)
        await turn(prompt, attempt)
        edited = await asyncio.to_thread(snapshot, prepared.clone) != before
        if attempt == 0 and new and not edited and not await has_new_commits(prepared):
            await asyncio.to_thread(discard, prepared)
            return Reply(NO_CHANGES)
        await ui.status("🧪 Запускаю проверки…")
        ok, checks = await tp.verify(prepared)
        if not ok:
            prompt = FIX_PROMPT + checks[-3000:]
            continue
        if not await has_new_commits(prepared):
            ok, checks = False, "Изменения не сохранены в коммит."
            prompt = SAVE_PROMPT
            continue
        break
    return report(prepared, ok, checks)


# --- Кнопки отчёта ---------------------------------------------------------------


async def act(slug: str, action: str) -> Reply:
    """publish | drop | merge | update | restart.N — одно для всех интерфейсов."""
    prepared = lookup(slug)
    if prepared is None:
        raise LookupError(
            "Задача не найдена (бот перезапускался?). Работай в копии вручную."
        )
    if action == "publish":
        text = "📤 " + await tp.publish_review(prepared)
        try:
            url = await tp.push_review(prepared)
            pr = await tp.open_pull_request(prepared, url)
        except Exception as exc:
            return Reply(
                text
                + "\nℹ️ Ветка review сохранена локально, на GitHub не отправлена: "
                + redact(str(exc))[:500],
                slug,
            )
        return Reply(
            text + f"\n🔀 Pull request открыт: {pr}\n"
            "На GitHub запущен CI. Когда он станет зелёным — жми «Слить».",
            slug,
            [Button("🔀 Слить", "merge")],
        )
    if action == "drop":
        await asyncio.to_thread(discard, prepared)
        return Reply("🗑 Отклонено. Копия удалена.", slug)
    if action == "merge":
        url = await tp.merge_pull_request(prepared)
        await asyncio.to_thread(discard, prepared)
        _done[slug] = prepared
        return Reply(
            f"✅ Слито на GitHub: {url}\nКопия удалена.",
            slug,
            [Button("⬇️ Обновить проект на сервере", "update")],
        )
    if action == "update":
        head = await asyncio.to_thread(tp.update_project, prepared.source)
        services = tp.project_services(prepared.source)
        return Reply(
            f"⬇️ {prepared.source.name} обновлён: {head}",
            slug,
            [
                Button(f"🔄 Перезапустить {n}", f"restart.{i}")
                for i, n in enumerate(services)
            ],
        )
    if action.startswith("restart."):
        services = tp.project_services(prepared.source)
        index = action.removeprefix("restart.")
        if not index.isdigit() or int(index) >= len(services):
            raise ValueError("Служба не относится к проекту")
        name = services[int(index)]
        await asyncio.to_thread(tp.restart_service, name)
        return Reply(f"✅ {name} перезапущена", slug)
    raise ValueError("Неизвестное действие")


# --- Обычная задача: предложить отправку коммитов -------------------------------


def commits_ahead(path: Path) -> int:
    """Сколько локальных коммитов не отправлено (0, если нет upstream)."""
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
    out = result.stdout.strip()
    return int(out) if result.returncode == 0 and out.isdigit() else 0


def tracks_push(path: Path | str | None) -> bool:
    """Предлагать push после обычной задачи: основной проект, не копия задачи."""
    return path is not None and "--" not in Path(path).name


def push_offer(path: Path, before: int, after: int) -> Reply | None:
    if after <= before:
        return None
    return Reply(
        f"📦 В {path.name} неотправленных коммитов: {after}.",
        buttons=[Button("📤 Отправить на GitHub", "push")],
    )
