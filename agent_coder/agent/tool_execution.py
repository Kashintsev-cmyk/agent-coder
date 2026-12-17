"""Исполнение инструментов и наблюдение за изменениями workspace."""

from __future__ import annotations

import hashlib
import logging
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

from agent_coder.config import config
from agent_coder.llm.types import ToolCall
from agent_coder.tools.registry import (
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
    normalize_tool_result,
)

logger = logging.getLogger(__name__)

_WORKSPACE_SNAPSHOT_EXCLUDED = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

# Инструменты, меняющие только git-индекс/историю.
_INDEX_ONLY_TOOLS = frozenset(
    {"git_add", "git_unstage", "git_commit", "agent_coder_checkpoint"}
)


def _workspace_snapshot(workspace: str | Path) -> dict[str, tuple[Any, ...]] | None:
    """Capture workspace entries; None means mutation detection was incomplete."""
    root = Path(workspace)
    if not root.is_dir():
        return None
    snapshot: dict[str, tuple[Any, ...]] = {}

    def raise_walk_error(error: OSError) -> None:
        raise error

    try:
        for current, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False, onerror=raise_walk_error
        ):
            current_path = Path(current)
            dirnames[:] = [
                name for name in dirnames if name not in _WORKSPACE_SNAPSHOT_EXCLUDED
            ]
            for name in dirnames + filenames:
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                info = path.lstat()
                signature: tuple[Any, ...]
                if stat.S_ISLNK(info.st_mode):
                    signature = ("symlink", os.readlink(path))
                elif stat.S_ISDIR(info.st_mode):
                    continue
                elif stat.S_ISREG(info.st_mode):
                    if config.SNAPSHOT_DEEP_HASH:
                        digest = hashlib.sha256()
                        with path.open("rb") as file:
                            for chunk in iter(lambda: file.read(64 * 1024), b""):
                                digest.update(chunk)
                        signature = ("file", info.st_mode, digest.hexdigest())
                    else:
                        # Дешёвая сигнатура: сравнивать достаточно size+mtime_ns
                        # (+inode на случай подмены файла). Хеш всех файлов
                        # стоил O(размер репо) на каждый небезопасный вызов;
                        # deep-хеш оставлен для отладки под SNAPSHOT_DEEP_HASH=1.
                        signature = (
                            "file",
                            info.st_mode,
                            info.st_size,
                            info.st_mtime_ns,
                            info.st_ino,
                        )
                else:
                    signature = ("other", info.st_mode, info.st_rdev)
                snapshot[relative] = signature
    except OSError:
        logger.warning("Не удалось полностью снять снимок workspace %s", root)
        return None
    return snapshot


async def execute_tool(
    tc: ToolCall, tool: Any, ctx: ToolContext
) -> ToolExecutionResult:
    safe_read_only_command = False
    if tc.name == "run_command":
        is_safe_call = getattr(tool, "is_safe_call", None)
        if callable(is_safe_call):
            try:
                safe_read_only_command = bool(is_safe_call(tc.arguments))
            except Exception:
                # Ошибка классификатора — сохраняем осторожный snapshot.
                safe_read_only_command = False

    observe_workspace = tc.name in (_INDEX_ONLY_TOOLS | {"git_push"}) or (
        tc.name == "run_command" and not safe_read_only_command
    )
    before = _workspace_snapshot(ctx.workspace) if observe_workspace else None
    try:
        raw = await tool.executor(tc.arguments, ctx)
        outcome = normalize_tool_result(raw, tool=tool)
    except Exception as e:
        logger.exception("tool %s failed", tc.name)
        outcome = ToolExecutionResult(
            f"Ошибка выполнения инструмента: {e}", ToolStatus.ERROR
        )

    if not observe_workspace:
        return outcome
    after = _workspace_snapshot(ctx.workspace)

    # git_commit.changed_paths перечисляет staged-файлы, а не изменения,
    # сделанные самим commit. Для него учитываем только реальный snapshot diff.
    reported_paths = () if tc.name == "git_commit" else outcome.changed_paths
    if before is None or after is None:
        return replace(
            outcome,
            changed_paths=reported_paths,
            possible_mutation=True,
        )

    changed_paths = {
        path
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
    }
    actual_paths = tuple(sorted(set(reported_paths) | changed_paths))
    if actual_paths != outcome.changed_paths:
        return replace(outcome, changed_paths=actual_paths)
    return outcome
