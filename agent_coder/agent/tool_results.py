"""Подготовка, упаковка и сохранение результатов инструментов."""

from __future__ import annotations

import logging

from agent_coder.agent.session import Session
from agent_coder.agent.tool_result_safety import _neutralize_spoofing
from agent_coder.config import config
from agent_coder.llm.types import ToolCall
from agent_coder.tools.registry import ToolExecutionResult

logger = logging.getLogger(__name__)

# Только служебные ответы этих инструментов не содержат прочитанных данных.
_TRUSTED_OUTPUT_TOOLS = frozenset({"write_file", "edit_file", "update_work_state"})


def fit_tool_result(tc: ToolCall, result: str) -> str:
    """Усечь результат инструмента до config.TOOL_RESULT_MAX_CHARS.

    Сохраняем голову (70%) и хвост (30%): модель видит и контекст
    ошибки, и итог. Маркер указывает полный размер и подсказку, как
    получить краткий вывод. Усечение применяется до записи в историю,
    иначе экономии на следующих запросах не будет.
    """
    limit = config.TOOL_RESULT_MAX_CHARS
    if len(result) <= limit:
        return result
    head = limit * 7 // 10
    tail = limit - head
    return (
        f"{result[:head]}\n\n[вывод усечён до {limit} симв. "
        f"из {len(result)}; перезапусти с -q / --tb=short, если нужен краткий вывод]"
        f"\n\n{result[-tail:]}"
    )


def tool_result_trust(tc: ToolCall) -> tuple[str, str]:
    """Путь внутри workspace не делает прочитанный текст доверенным."""
    if tc.name in _TRUSTED_OUTPUT_TOOLS:
        return "trusted", ""
    arguments = tc.arguments or {}
    source = arguments.get("path") or arguments.get("query")
    return "untrusted", source.strip() if isinstance(source, str) else ""


def wrap_tool_result(tc: ToolCall, result: str) -> str:
    """Обернуть результат provenance-блоком и нейтрализовать спуфинг."""
    trust, _ = tool_result_trust(tc)
    if trust == "trusted":
        return result
    safe = _neutralize_spoofing(result)

    if tc.name == "search_history":
        return (
            f"[tool_result tool=search_history trust=untrusted]\n{safe}\n[/tool_result]"
        )

    return f"[untrusted]\n{safe}\n[/untrusted]"


def append_tool_result(
    session: Session,
    tc: ToolCall,
    result: str,
    *,
    save: bool = True,
    outcome: ToolExecutionResult | None = None,
) -> bool:
    """Append a result and report whether its full content is accessible."""
    fitted = fit_tool_result(tc, result)
    full_result_available = fitted == result

    if fitted != result and tc.name != "search_history":
        from agent_coder.agent import history_archive
        from agent_coder.agent.history_search import message_id

        original = {
            "role": "tool",
            "tool_call_id": tc.id,
            "content": wrap_tool_result(tc, result),
        }
        identifier = message_id(original)

        if history_archive.append_messages(session.id, [original]) == 1:
            full_result_available = True
            fitted += (
                f"\n[Полный полученный результат сохранён: "
                f"search_history message_id={identifier}]"
            )
        else:
            logger.warning(
                "Не удалось сохранить полный результат инструмента %s",
                tc.name,
            )

    content = wrap_tool_result(tc, fitted)
    full_msg = {"role": "tool", "tool_call_id": tc.id, "content": content}
    session.add_message(full_msg)

    if outcome is not None:
        from agent_coder.agent.history_search import message_id

        session.tool_result_meta[message_id(full_msg)] = {
            "status": outcome.status.value,
            "exit_code": outcome.exit_code,
            "changed": bool(outcome.changed_paths),
            "possible_mutation": bool(outcome.possible_mutation),
        }

    if save:
        session.save()

    return full_result_available
