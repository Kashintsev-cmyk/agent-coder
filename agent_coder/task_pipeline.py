"""«Задача под ключ»: изолированная копия → работа агента → review-ветка.

Отраслевая схема (Copilot coding agent, Codex cloud, Claude Code on the web):
каждая задача получает свою чистую копию и свою ветку, подготовка идёт с сетью,
сам агент и проверки работают офлайн, результат попадает в отдельную
review-ветку проекта. Push в master, слияние и перезапуск служб здесь
не выполняются: они остаются за владельцем.

Модуль только склеивает уже проверенные операции (isolate, bootstrap,
isolated checks, integrate) и их защиты; новых прав он не выдаёт, кроме
разрешения на автономию для только что созданной копии — ровно как /isolate.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

EXCLUDED_ENV = "AGENT_CODER_PIPELINE_EXCLUDED"
EXCLUDED_DEFAULT = "futures_3.0"
MAX_FIX_ATTEMPTS = 3

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_TRANSLIT = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Prepared:
    source: Path
    clone: Path
    branch: str
    slug: str

    @property
    def review(self) -> str:
        return f"agent-{self.slug}"


def excluded_projects() -> set[str]:
    raw = os.getenv(EXCLUDED_ENV, EXCLUDED_DEFAULT)
    return {item.strip() for item in re.split(r"[,:;]", raw) if item.strip()}


def is_excluded(project: Path) -> bool:
    names = excluded_projects()
    return project.name in names or str(project) in names


def task_slug(task: str, now: datetime | None = None) -> str:
    """Короткое латинское имя задачи + метка времени (уникальность)."""
    words = re.findall(r"[a-z0-9]+", task.lower().translate(_TRANSLIT))
    base = "-".join(words[:4])[:20].strip("-") or "task"
    stamp = (now or datetime.now(UTC)).strftime("%m%d%H%M%S")
    return f"{base}-{stamp}"


def clone_name(project: str, slug: str) -> str:
    """Имя соседней копии: префикс проекта + slug, не длиннее 40 символов."""
    prefix = re.sub(r"[^A-Za-z0-9_.-]", "-", project).strip("-.")[:12] or "p"
    room = 40 - len(prefix) - 2
    if len(slug) > room:
        base, _, stamp = slug.rpartition("-")
        base = base[: max(room - len(stamp) - 1, 1)].rstrip("-.") or "t"
        slug = f"{base}-{stamp}"
    name = f"{prefix}--{slug}"
    if not _NAME.fullmatch(name):
        raise ValueError("Не удалось построить имя копии")
    return name


def _check_writable(source: Path, clone: Path) -> None:
    from agent_coder.telegram.git_operations import write_allowed

    if is_excluded(source):
        raise ValueError(
            f"Проект {source.name} исключён из режима «под ключ». Работай вручную."
        )
    if not write_allowed(source) or not write_allowed(clone):
        raise ValueError("Проект или копия вне области разрешённой записи")


async def prepare(source: Path, task: str, *, now: datetime | None = None) -> Prepared:
    """Этап 1: независимая копия HEAD в ветке agent/<slug> + автономия для неё."""
    source = source.resolve(strict=True)
    slug = task_slug(task, now)
    name = clone_name(source.name, slug)
    branch = f"agent/{slug}"
    clone = source.parent / name
    _check_writable(source, clone)

    from agent_coder.autonomy_grants import grant_new_clone
    from agent_coder.codex.git_operations import operation
    from agent_coder.workspace_lock import acquire

    lease = await acquire(source)
    try:
        fingerprint, _ = await operation(source, lease, "isolate", [name, branch])
        await operation(source, lease, "isolate", [name, branch], expected=fingerprint)
    finally:
        lease.release()

    clone = clone.resolve(strict=True)
    grant_new_clone(clone)
    return Prepared(source=source, clone=clone, branch=branch, slug=slug)


async def setup(prepared: Prepared) -> str:
    """Фаза подготовки (с сетью): зависимости и smoke-тест в копии."""
    from agent_coder.scaffold import bootstrap_project

    clone = prepared.clone
    if not (clone / "pyproject.toml").is_file():
        return "Подготовка пропущена: в проекте нет pyproject.toml"
    await asyncio.to_thread(bootstrap_project, clone, workspace=clone.parent)
    return "Окружение готово"


async def verify(prepared: Prepared) -> tuple[bool, str]:
    """Офлайн-проверки в bwrap: pytest, затем ruff. Сеть и .git недоступны."""
    from agent_coder.isolated_tests import check_allowed, run_suite
    from agent_coder.workspace_lock import acquire

    if not check_allowed(prepared.clone, True):
        raise ValueError("Для копии нет разрешения на автономные проверки")
    reports: list[str] = []
    lease = await acquire(prepared.clone)
    try:
        for check in ("pytest", "ruff"):
            ok, output = await run_suite(prepared.clone, lease, check)
            reports.append(f"{check}: {'ok' if ok else 'FAIL'}\n{output[-1500:]}")
            if not ok:
                return False, "\n\n".join(reports)
    finally:
        lease.release()
    return True, "\n\n".join(reports)


async def publish_review(prepared: Prepared) -> str:
    """Этап 3 (локально): перенести коммиты копии в review/agent-<slug> проекта."""
    from agent_coder.codex.integration import integrate
    from agent_coder.workspace_lock import acquire

    args = [prepared.clone.name, prepared.review]
    lease = await acquire(prepared.source)
    try:
        token, _ = await integrate(prepared.source, lease, args)
        _, result = await integrate(prepared.source, lease, args, expected=token)
    finally:
        lease.release()
    return result
