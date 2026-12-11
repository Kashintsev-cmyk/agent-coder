"""Инструмент: список файлов."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from agent_coder.tools._read_target import resolve_read_target
from agent_coder.tools._scope import in_scope
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".agent-coder",
    ".next",
    "dist",
    "build",
    # B9.5: кеши инструментов и IDE — в 3e2513be list_files отдал
    # 30K+ символов из .mypy_cache/ и .venv310/ (модель жгла токены).
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".cache",
    ".tox",
    ".idea",
    ".vscode",
    "htmlcov",
}
# B9.5: .venv310/.venv311/... и *.egg-info — по префиксу/суффиксу,
# чтобы не перечислять все версии Python.
SKIP_PREFIXES: tuple[str, ...] = (".venv",)
SKIP_SUFFIXES: tuple[str, ...] = (".egg-info",)
MAX_ENTRIES = 500
TIMEOUT_SEC = 60


def _is_skipped_dir(part: str) -> bool:
    """Директория в скип-листе (точное имя, префикс .venv*, суффикс *.egg-info)."""
    if part in SKIP_DIRS:
        return True
    if any(part.startswith(p) for p in SKIP_PREFIXES):
        return True
    return bool(any(part.endswith(s) for s in SKIP_SUFFIXES))


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    sub = (args.get("path") or ".").strip()
    route, error = resolve_read_target(ctx, sub)
    if route is None:
        return _error(f"Ошибка: {error}")

    base = route.root
    target = route.path
    if not route.external and not in_scope(sub, ctx.audit_scopes):
        return _error(
            f"Ошибка: {sub!r} вне области аудита {ctx.audit_scopes}. "
            f"Используй один из путей: {ctx.audit_scopes}"
        )

    if not target.exists():
        return _error(f"Не найдено: {sub}")
    if not target.is_dir():
        return _error(f"Не директория: {sub}")

    pattern = args.get("pattern") or "*"
    recursive = args.get("recursive", True)
    try:
        entries = await asyncio.wait_for(
            asyncio.to_thread(
                _collect_entries,
                target,
                base,
                pattern,
                recursive,
            ),
            timeout=TIMEOUT_SEC,
        )
    except TimeoutError:
        return _error(f"list_files: таймаут {TIMEOUT_SEC}с (обход не завершился)")

    if not entries:
        return _ok(f"Пусто: {sub}")
    if route.external:
        entries = [
            f"{route.label}/{entry}" if not entry.startswith("...") else entry
            for entry in entries
        ]
    return _ok("\n".join(entries))


def _error(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.ERROR)


def _ok(output: str) -> ToolExecutionResult:
    return ToolExecutionResult(output, ToolStatus.SUCCESS_NO_CHANGE)


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """Совместимая обёртка: текст результата без структуры."""
    return (await _execute_result(args, ctx)).output


def _collect_entries(
    target: Path, base: Path, pattern: str, recursive: bool = True
) -> list[str]:
    """Синхронный сбор (в отдельном потоке, чтобы не блокировать loop)."""
    entries: list[str] = []
    for p in sorted(target.rglob(pattern) if recursive else target.glob(pattern)):
        if any(_is_skipped_dir(part) for part in p.relative_to(target).parts):
            continue
        rel = p.relative_to(base)
        suffix = "/" if p.is_dir() else ""
        entries.append(f"{rel}{suffix}")
        if len(entries) >= MAX_ENTRIES:
            entries.append(f"... (обрезано на {MAX_ENTRIES})")
            break
    return entries


list_files_tool = Tool(
    name="list_files",
    description=(
        "Показать файлы и папки в рабочей директории рекурсивно. "
        "Игнорирует .git, node_modules, __pycache__, .venv*, .mypy_cache, "
        ".pytest_cache, .ruff_cache, *.egg-info и т.п."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Подпапка (по умолчанию '.')"},
            "recursive": {
                "type": "boolean",
                "description": "Искать во вложенных каталогах (по умолчанию true)",
            },
            "pattern": {
                "type": "string",
                "description": "Glob-шаблон (например '*.py')",
            },
        },
    },
    executor=_execute_result,
    read_only=True,
)
