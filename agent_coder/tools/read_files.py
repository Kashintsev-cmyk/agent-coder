"""read_files: пакетное чтение нескольких файлов за один вызов инструмента.

Не новая логика чтения: каждый путь проходит через read_file._execute, поэтому
scope аудита, отказ от полного перечитывания и лимиты строк/байт наследуются.
Экономия — один round-trip модели вместо N ходов.
"""

from __future__ import annotations

from typing import Any

from agent_coder.agent.work_state import make_read_digest
from agent_coder.config import config
from agent_coder.tools.read_file import _execute_result as _read_one
from agent_coder.tools.registry import (
    ReadFragment,
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

# Максимум путей за один вызов.
MAX_BATCH_FILES = 10
# Общий кап ответа на вызов: сверх него оставшиеся пути не читаются.
MAX_TOTAL_BYTES = 120_000
# Defense-in-depth: даже если READ_MAX_LINE_CHARS поднят через env,
# батч не отдаст в LLM строку длиннее этого. Совпадает с дефолтом read_file.
MAX_BATCH_LINE_CHARS = 2_000


def _clip_batch_line(line: str, limit: int = MAX_BATCH_LINE_CHARS) -> str:
    if len(line) <= limit:
        return line
    return f"{line[:limit]}…[+{len(line) - limit} симв.]"


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    raw = args.get("paths")
    if not isinstance(raw, list):
        return ToolExecutionResult(
            "Ошибка: paths должен быть списком путей", ToolStatus.ERROR
        )
    items = [{"path": p.strip()} if isinstance(p, str) else p for p in raw]
    if any(
        not isinstance(p, dict)
        or not isinstance(p.get("path"), str)
        or not p["path"].strip()
        for p in items
    ):
        return ToolExecutionResult(
            "Ошибка: каждый элемент должен содержать путь", ToolStatus.ERROR
        )
    paths = [p["path"].strip() for p in items]
    if not paths:
        return ToolExecutionResult(
            "Ошибка: не указан ни один путь в paths", ToolStatus.ERROR
        )
    if len(paths) > MAX_BATCH_FILES:
        return ToolExecutionResult(
            f"Слишком много путей ({len(paths)}). "
            f"Максимум {MAX_BATCH_FILES} за вызов — разбей на несколько вызовов.",
            ToolStatus.ERROR,
        )

    ast_batch = any("symbol" in item or item.get("outline") for item in items)
    parts: list[str] = []
    fragments: list[ReadFragment] = []
    used = 0
    status = ToolStatus.SUCCESS_NO_CHANGE
    for i, rel in enumerate(paths):
        request = dict(items[i], path=rel)
        result = await _read_one(request, ctx)
        # Пере-обрезаем каждую строку на уровне батча (см. MAX_BATCH_LINE_CHARS).
        output = "\n".join(_clip_batch_line(ln) for ln in result.output.splitlines())
        size = len(output.encode("utf-8", errors="replace"))
        if (
            ast_batch
            and sum(len(part) + 2 for part in parts) + len(output)
            > config.TOOL_RESULT_MAX_CHARS - 256
        ):
            parts.append(
                f"… лимит ответа. Запроси элементы с №{i + 1} отдельно, используй symbol или offset/limit."
            )
            break
        if used + size > MAX_TOTAL_BYTES:
            skipped = ", ".join(paths[i:])
            parts.append(
                f"… лимит {MAX_TOTAL_BYTES} байт на вызов: не включены в ответ {skipped}. "
                f"Запроси их отдельным вызовом."
            )
            break
        used += size
        parts.append(output)
        fragments.extend(result.read_fragments)
        if result.status == ToolStatus.ERROR:
            status = ToolStatus.ERROR
        elif result.status == ToolStatus.REJECTED and status != ToolStatus.ERROR:
            status = ToolStatus.REJECTED
        # Digest пишем только для успешных результатов, не по текстовому префиксу.
        if ctx.read_paths is not None and result.status == ToolStatus.SUCCESS_NO_CHANGE:
            digest = make_read_digest(rel, output)
            if digest:
                ctx.read_paths[rel] = digest
    return ToolExecutionResult(
        "\n\n".join(parts),
        status,
        read_fragments=tuple(fragments),
    )


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """String-output compatibility wrapper for direct callers and tests."""
    return (await _execute_result(args, ctx)).output


read_files_tool = Tool(
    name="read_files",
    description=(
        "Прочитать несколько файлов из рабочей директории за один вызов. "
        "Каждый путь — как у read_file (с нумерацией строк). "
        f"Не более {MAX_BATCH_FILES} путей за вызов. Элемент — путь или объект "
        "с path и offset/limit или для .py symbol либо outline."
    ),
    parameters={
        "type": "object",
        "properties": {
            "paths": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "symbol": {"type": "string"},
                                "outline": {"type": "boolean"},
                                "offset": {"type": "integer", "minimum": 0},
                                "limit": {"type": "integer", "minimum": 0},
                            },
                            "required": ["path"],
                        },
                    ]
                },
                "description": "Пути относительно workspace",
            },
        },
        "required": ["paths"],
    },
    executor=_execute_result,
    read_only=True,
)
