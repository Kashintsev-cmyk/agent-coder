"""Локальная проекция истории без изменения сохранённых сообщений."""

from __future__ import annotations

import json
from typing import Any

from agent_coder.agent.tool_result_safety import _neutralize_spoofing
from agent_coder.tools.registry import ToolStatus


def _unwrap_historical_result(content: str, name: str) -> str:
    """Извлечь тело результата старого или нового формата."""
    prefix = "[untrusted]\n"
    suffix = "\n[/untrusted]"

    if content.startswith(prefix) and content.endswith(suffix):
        return content[len(prefix) : -len(suffix)]

    header, separator, body = content.partition("\n")
    suffix = "\n[/tool_result]"

    if (
        separator
        and header.startswith(f"[tool_result tool={name} ")
        and header.endswith(" trust=untrusted]")
        and body.endswith(suffix)
    ):
        return body[: -len(suffix)]

    return content


_HISTORICAL_TOOL_LIMITS: dict[str, int] = {
    "search": 1500,
    "list_files": 1500,
    "git_diff": 2000,
    "git_show": 2000,
    "git_log": 1500,
    "git_status": 1500,
    "run_command": 2500,
    "run_checks": 3000,
}


_HISTORICAL_STATUS_REQUIRED = frozenset(
    {
        "run_command",
        "run_checks",
    }
)


_HISTORICAL_READ_TOOLS = frozenset({"read_file", "read_files"})


def _compact_consumed_read_results(
    messages: list[dict[str, Any]],
    *,
    stable_upto: int | None = None,
    tool_result_meta: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Уплотнить использованные результаты в проекции прошлых ходов.

    Оригинальная история не изменяется вызывающим кодом.
    Граница текущего хода сохраняет стабильность prefix-кеша.
    """
    from agent_coder.agent.history_search import message_id

    boundary = len(messages) if stable_upto is None else stable_upto
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    last_assistant = -1

    for index, message in enumerate(messages[:boundary]):
        if message.get("role") != "assistant":
            continue

        last_assistant = index

        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue

            function = tool_call.get("function") or {}
            if not isinstance(function, dict):
                continue

            name = function.get("name")
            call_id = tool_call.get("id")

            if not isinstance(name, str) or not call_id:
                continue
            if (
                name not in _HISTORICAL_READ_TOOLS
                and name not in _HISTORICAL_TOOL_LIMITS
            ):
                continue

            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (TypeError, ValueError):
                    arguments = {}

            if not isinstance(arguments, dict):
                arguments = {}

            calls[str(call_id)] = (name, arguments)

    compacted = 0

    for index, message in enumerate(messages[:boundary]):
        if message.get("role") != "tool" or index >= last_assistant:
            continue

        call = calls.get(str(message.get("tool_call_id") or ""))
        if call is None:
            continue

        name, arguments = call
        content = message.get("content")

        if not isinstance(content, str) or not content:
            continue

        body = _unwrap_historical_result(content, name)

        if body.startswith(
            (
                "[Результат чтения ",
                "[Исторический результат ",
            )
        ):
            continue

        # Успешный exit code не гарантирует отсутствия диагностических
        # сообщений. Сохраняем потенциально важный вывод команд и проверок.
        if name in _HISTORICAL_STATUS_REQUIRED and any(
            marker in body.casefold()
            for marker in (
                "warning",
                "error",
                "fatal:",
                "traceback",
                "permission denied",
                "skipped",
                "failed",
                "предупреждение",
                "ошибка",
                "пропущено",
                "не удалось",
                "отказано",
            )
        ):
            continue

        identifier = message_id(message)
        metadata = (tool_result_meta or {}).get(identifier)

        if metadata is not None:
            # Известный статус важнее эвристики по содержимому.
            if (
                metadata.get("status") != ToolStatus.SUCCESS_NO_CHANGE.value
                or metadata.get("changed") is not False
                or metadata.get("possible_mutation") is not False
            ):
                continue

            exit_code = metadata.get("exit_code")

            if name in _HISTORICAL_STATUS_REQUIRED:
                if type(exit_code) is not int or exit_code != 0:
                    continue
            elif exit_code is not None and exit_code != 0:
                continue
        else:
            # Команды без подтверждённого статуса не сокращаем.
            if name in _HISTORICAL_STATUS_REQUIRED:
                continue

            # Совместимость со старыми сессиями.
            lowered = content.casefold()
            if any(
                marker in lowered
                for marker in (
                    "ошибка",
                    "error",
                    "fatal:",
                    "traceback",
                    "permission denied",
                    "отказано",
                    "пропущено",
                    "отклонено",
                    "не удалось",
                )
            ):
                continue

        recovery = (
            f"search_history message_id={identifier}. "
            "Исторические данные могут быть устаревшими."
        )

        if name in _HISTORICAL_READ_TOOLS:
            raw_paths = (
                arguments.get("paths")
                if name == "read_files"
                else [arguments.get("path")]
            )

            paths: list[str] = []
            if isinstance(raw_paths, list):
                for item in raw_paths:
                    path = item.get("path") if isinstance(item, dict) else item
                    if isinstance(path, str) and path.strip():
                        paths.append(path.strip())

            label = ", ".join(paths[:5])[:500] or name
            if len(paths) > 5:
                label += f" и ещё {len(paths) - 5}"

            ranges = [
                line.strip()
                for line in content.splitlines()
                if "(строки " in line and line.rstrip().endswith(":")
            ]
            range_note = ""
            if ranges:
                range_note = " Диапазон: " + "; ".join(ranges[:10])[:1200] + "."

            projected = (
                f"[Результат чтения {_neutralize_spoofing(label)} "
                "убран из контекста после использования."
                f"{_neutralize_spoofing(range_note)} "
                f"{recovery} "
                "Для текущего состояния используй read_file.]"
            )
        else:
            limit = _HISTORICAL_TOOL_LIMITS[name]
            if len(content) <= limit:
                continue

            header = f"[Исторический результат {name} сокращён. {recovery}]"
            separator = "\n…[часть исторического результата скрыта]…\n"
            prefix = "[untrusted]\n"
            suffix = "\n[/untrusted]"
            budget = (
                limit - len(header) - len(separator) - len(prefix) - len(suffix) - 1
            )
            head = budget * 7 // 10
            tail = budget - head

            safe_body = _neutralize_spoofing(body)
            excerpt = safe_body[:head] + separator + safe_body[-tail:]

            projected = header + "\n" + excerpt

            projected = prefix + projected + suffix

            if len(projected) > limit or len(projected) >= len(content):
                continue

        if len(projected) >= len(content):
            continue

        message["content"] = projected
        compacted += 1

    return compacted


_VERIFICATION_REMINDER_PREFIX = "[ПРОВЕРКА ИЗМЕНЕНИЙ]"


def _is_turn_start(message: dict[str, Any]) -> bool:
    """`user`-сообщение, которым начинается ход (не служебное напоминание)."""
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return not content.startswith(_VERIFICATION_REMINDER_PREFIX)
    return True


def _compactable_before(messages: list[dict[str, Any]]) -> int:
    """Индекс, до которого tool-результаты уже можно сжимать.

    Граница — сообщение, которым начался текущий ход (task `user`).
    Всё до неё принадлежит завершённым ходам. Внутри хода граница не
    сдвигается: ни новые tool-вызовы, ни `verification_reminder` (тоже
    `user`, но служебный) её не двигают. Поэтому каждый запрос хода —
    префикс следующего, и prefix-кеш провайдера не инвалидируется.

    Результат чтения, отправленный полным в начале хода, в этом же ходу
    остаётся полным; сжатие происходит один раз на старте следующего хода.
    """
    for index in range(len(messages) - 1, -1, -1):
        if _is_turn_start(messages[index]):
            return index
    return 0


def project_history(
    messages: list[dict[str, Any]],
    *,
    tool_result_meta: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Локальная проекция истории без изменения оригинала."""
    history = [dict(message) for message in messages]
    _compact_consumed_read_results(
        history,
        stable_upto=_compactable_before(history),
        tool_result_meta=tool_result_meta,
    )
    return history
