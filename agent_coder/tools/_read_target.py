"""Безопасное разрешение путей для файловых инструментов чтения."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agent_coder.tools.registry import ToolContext


@dataclass(frozen=True)
class ReadTarget:
    root: Path
    path: Path
    external: bool
    label: str


def resolve_read_target(
    ctx: ToolContext, raw_path: str
) -> tuple[ReadTarget | None, str | None]:
    """Разрешить путь внутри workspace или подключённого @alias."""
    raw = raw_path.strip()

    if raw.startswith("@"):
        name, sep, tail = raw[1:].partition("/")
        projects = ctx.readonly_projects or {}
        if not name or name not in projects:
            return None, f"Неизвестный read-only проект в пути: {raw}"
        root = Path(projects[name]).expanduser().resolve()
        if not root.is_dir():
            return None, f"Подключённый проект недоступен: @{name}"
        try:
            target = (root / (tail if sep else ".")).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            return None, f"Путь выходит за пределы read-only проекта @{name}"
        if ctx.audit_scopes:
            return None, "В AUDIT со scope чтение подключённых проектов запрещено"
        return ReadTarget(root, target, True, f"@{name}"), None

    root = Path(ctx.workspace).resolve()
    try:
        target = (root / (raw or ".")).resolve()
        target.relative_to(root)
    except (ValueError, OSError):
        return None, f"Путь вне workspace: {raw}"
    return ReadTarget(root, target, False, ""), None
