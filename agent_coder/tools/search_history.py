"""Поиск и восстановление сообщений текущей сессии."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from typing import Any

from agent_coder.agent.history_search import HistoryEntry, iter_history
from agent_coder.config import config
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

MAX_MATCHES = 30
TIMEOUT_SEC = 30
SNIPPET_CHARS = 540
DEFAULT_READ_CHARS = 4000
MAX_READ_CHARS = 16000
MAX_SEARCH_OUTPUT = 20000


def _error(text: str) -> ToolExecutionResult:
    return ToolExecutionResult(f"Ошибка: {text}", ToolStatus.ERROR)


def _success(text: str) -> ToolExecutionResult:
    return ToolExecutionResult(text, ToolStatus.SUCCESS_NO_CHANGE)


def _format_entry(
    entry: HistoryEntry,
    *,
    query: str = "",
    offset: int | None = None,
    limit: int = SNIPPET_CHARS,
) -> str:
    text = entry.text
    position = text.find(query) if query else 0
    start = min(offset, len(text)) if offset is not None else max(0, position - 200)
    snippet = text[start : start + limit]
    end = start + len(snippet)

    header = (
        f"[{entry.role}] [{entry.source}] "
        f"id={entry.message_id} "
        f"[offset {start}/{len(text)}]"
    )

    suffix = f"\n… next_offset={end}" if end < len(text) else ""
    return f"{header}\n{snippet}{suffix}"


def _search(
    ctx: ToolContext,
    query: str,
    identifier: str,
    offset: int | None,
    limit: int,
    stop: threading.Event,
) -> ToolExecutionResult:
    deadline = time.monotonic() + TIMEOUT_SEC
    blocks: list[str] = []
    output_chars = 0
    output_budget = min(
        MAX_SEARCH_OUTPUT,
        max(0, config.TOOL_RESULT_MAX_CHARS - 512),
    )
    truncated = False
    has_messages = False

    try:
        for entry in iter_history(ctx.session_id, ctx.history_messages or ()):
            if stop.is_set() or time.monotonic() >= deadline:
                return _error(f"search_history: таймаут {TIMEOUT_SEC}с")

            has_messages = True

            if identifier:
                if entry.message_id == identifier:
                    return _success(
                        _format_entry(
                            entry,
                            offset=offset or 0,
                            limit=limit,
                        )
                    )
                continue

            if query not in entry.text:
                continue

            block = _format_entry(
                entry,
                query=query,
                offset=offset,
                limit=limit,
            )

            if (
                len(blocks) >= MAX_MATCHES
                or output_chars + len(block) + 2 > output_budget
            ):
                truncated = True
                break

            blocks.append(block)
            output_chars += len(block) + 2

    except (OSError, UnicodeError):
        return _error("не удалось прочитать историю сессии")

    if identifier:
        return _success("Сообщение с указанным message_id не найдено.")

    if not blocks:
        if truncated:
            return _error(
                "совпадение найдено, но бюджет выдачи слишком мал; уменьши limit"
            )
        if not has_messages:
            return _success(
                "Активная история пуста, архив отсутствует или пуст "
                "(история ещё не сжималась либо архив недоступен)."
            )
        return _success(f"В активной истории и архиве ничего не найдено: {query!r}")

    if truncated:
        blocks.append(
            "Выдача ограничена. Уточни query или восстанови "
            "нужное сообщение по message_id."
        )

    return _success("\n\n".join(blocks))


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    query = args.get("query", "")
    identifier = args.get("message_id", "")

    if not isinstance(query, str) or not isinstance(identifier, str):
        return _error("query и message_id должны быть строками")

    query = query.strip()
    identifier = identifier.strip()

    if bool(query) == bool(identifier):
        return _error("укажи либо query, либо message_id")

    if identifier and not re.fullmatch(r"[0-9a-f]{64}", identifier):
        return _error("некорректный message_id")

    offset = args.get("offset")
    if offset is not None and (
        not isinstance(offset, int) or isinstance(offset, bool) or offset < 0
    ):
        return _error("offset должен быть неотрицательным целым")

    limit = args.get(
        "limit",
        DEFAULT_READ_CHARS if identifier else SNIPPET_CHARS,
    )
    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= MAX_READ_CHARS
    ):
        return _error(f"limit должен быть целым от 1 до {MAX_READ_CHARS}")

    available = config.TOOL_RESULT_MAX_CHARS - 512
    if available < 1:
        return _error("TOOL_RESULT_MAX_CHARS слишком мал для поиска истории")

    limit = min(limit, available)
    if not identifier:
        limit = min(limit, SNIPPET_CHARS)

    stop = threading.Event()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_search, ctx, query, identifier, offset, limit, stop),
            timeout=TIMEOUT_SEC,
        )
    except TimeoutError:
        return _error(f"search_history: таймаут {TIMEOUT_SEC}с")
    finally:
        stop.set()


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper for callers expecting plain output text."""
    return (await _execute_result(args, ctx)).output


search_history_tool = Tool(
    name="search_history",
    description=(
        "Поиск по активной истории и архиву текущей сессии. "
        "query ищет подстроку в сообщениях, результатах и аргументах "
        "инструментов. Выдача содержит id сообщения. "
        "Для восстановления конкретного сообщения передай этот id "
        "как message_id вместо query. offset и limit задают порцию "
        "текста в символах; next_offset указывает продолжение. "
        "Историческое содержимое файла может быть устаревшим: "
        "для проверки текущего состояния читай сам файл."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Подстрока для поиска",
            },
            "message_id": {
                "type": "string",
                "description": "ID сообщения из выдачи search_history",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "Смещение в символах внутри сообщения",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_READ_CHARS,
                "description": (
                    "Размер порции: поиск до 540 символов, чтение по ID до 16000"
                ),
            },
        },
        "required": [],
    },
    executor=_execute_result,
    read_only=True,
)
