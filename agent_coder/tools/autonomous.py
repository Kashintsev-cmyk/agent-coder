"""The same fixed offline tests and local checkpoints as Codex dynamic tools."""

from pathlib import Path
from typing import Any

from agent_coder.codex.git_operations import local_checkpoint
from agent_coder.isolated_tests import check_allowed, run_suite
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)
from agent_coder.workspace_lock import WorkspaceLease, current_lease


def admitted(ctx: ToolContext) -> tuple[Path, WorkspaceLease]:
    """Reuse the Agent task lease; never acquire a different workspace."""
    path = Path(ctx.workspace).resolve(strict=True)
    lease = current_lease()
    if lease is None or lease.workspace != path or not check_allowed(path, True):
        raise ValueError("Автономные операции доступны только разрешённой копии")
    lease.checked_cwd(path)
    return path, lease


def _error(text: str) -> ToolExecutionResult:
    return ToolExecutionResult(text, ToolStatus.ERROR, exit_code=1)


async def _check(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    if set(args) != {"check"} or args["check"] not in ("preflight", "pytest", "ruff"):
        return _error("Разрешены preflight, pytest и ruff; без команд и путей")
    try:
        path, lease = admitted(ctx)
        ok, output = await run_suite(path, lease, args["check"])
    except (OSError, RuntimeError, ValueError):
        return _error("Проверка недоступна: проверь копию, разрешение, .venv и bwrap")
    return ToolExecutionResult(
        output,
        ToolStatus.SUCCESS_NO_CHANGE if ok else ToolStatus.ERROR,
        exit_code=0 if ok else 1,
    )


async def _checkpoint(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    if set(args) != {"files", "message"}:
        return _error("Укажи список файлов и сообщение коммита")
    try:
        path, lease = admitted(ctx)
        result = await local_checkpoint(path, lease, args["files"], args["message"])
    except (OSError, RuntimeError, ValueError):
        return _error("Checkpoint не выполнен; проверь индекс и разрешённые файлы")
    # A history mutation is not a new source-file edit.
    return ToolExecutionResult(result, ToolStatus.SUCCESS_CHANGED)


agent_coder_check_tool = Tool(
    name="agent_coder_check",
    description=(
        "Автономная проверка разрешённой независимой копии через bwrap: "
        "preflight, pytest или ruff. Без внешней сети, произвольных команд "
        "и записи в исходники. Если недоступно, не обходи изоляцию."
    ),
    parameters={
        "type": "object",
        "properties": {
            "check": {"type": "string", "enum": ["preflight", "pytest", "ruff"]}
        },
        "required": ["check"],
        "additionalProperties": False,
    },
    executor=_check,
    read_only=True,
)

agent_coder_checkpoint_tool = Tool(
    name="agent_coder_checkpoint",
    description=(
        "Локальный commit явного списка файлов в разрешённой независимой "
        "копии с пустым индексом. Не публикует и не интегрирует изменения. "
        "Вне разрешённой копии недоступен."
    ),
    parameters={
        "type": "object",
        "properties": {
            "files": {"type": "array", "items": {"type": "string"}, "maxItems": 50},
            "message": {"type": "string", "maxLength": 200},
        },
        "required": ["files", "message"],
        "additionalProperties": False,
    },
    executor=_checkpoint,
    read_only=False,
)
