"""Реестр инструментов: схема для LLM + выполнение + режимы."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from agent_coder.llm.types import Usage


class ToolStatus(StrEnum):
    """Внутренний статус выполнения инструмента; не показывается модели."""

    SUCCESS_CHANGED = "success_changed"
    SUCCESS_NO_CHANGE = "success_no_change"
    SUCCESS_EFFECT_UNKNOWN = "success_effect_unknown"
    ERROR = "error"
    REJECTED = "rejected"


@dataclass(frozen=True)
class ReadFragment:
    """Фактически возвращённый инструментом фрагмент файла."""

    path: str
    start: int
    end: int
    digest: str


@dataclass(frozen=True)
class ToolExecutionResult:
    """Структурированный результат инструмента и прежний текст для модели."""

    output: str
    status: ToolStatus
    exit_code: int | None = None
    changed_paths: tuple[str, ...] = ()
    possible_mutation: bool = False
    read_fragments: tuple[ReadFragment, ...] = ()
    discovery_facts: tuple[str, ...] = ()
    full_result_available: bool = True


def normalize_tool_result(
    raw: str | ToolExecutionResult,
    *,
    tool: Tool,
) -> ToolExecutionResult:
    """Нормализовать legacy-строку по контракту инструмента.

    Новый инструмент должен возвращать ToolExecutionResult. legacy-строки
    классифицируются ради обратной совместимости.
    """
    if isinstance(raw, ToolExecutionResult):
        return raw

    output = str(raw)
    stripped = output.lstrip()
    if stripped.startswith("Отклонено"):
        status = ToolStatus.REJECTED
    elif stripped.startswith(("Ошибка", "Команда прервана", "🛑")):
        status = ToolStatus.ERROR
    elif tool.read_only:
        status = ToolStatus.SUCCESS_NO_CHANGE
    else:
        # Текстовый ответ не доказывает, что операция изменила состояние.
        status = ToolStatus.SUCCESS_EFFECT_UNKNOWN
    return ToolExecutionResult(output=output, status=status)


ToolExecutor = Callable[
    [dict[str, Any], "ToolContext"], Awaitable[str | ToolExecutionResult]
]
SafeCheck = Callable[[dict[str, Any]], bool]


@dataclass
class ToolContext:
    """Что видит инструмент при выполнении.

    work_state — узкий handle над Session.work_state (не вся Session),
    по образцу Cline TaskState / Codex ToolInvocation. None — для tools,
    которым state не нужен (все, кроме update_work_state).
    """

    workspace: str
    yolo: bool = False
    session_id: str = ""  # для search_history (архив сжатой истории)
    work_state: Any | None = None  # WorkStateHandle; Any — без цикла импортов
    # Прочитанные файлы {path: digest} для краткой подсказки в prompt.
    # Это не блокирует повторное чтение актуального содержимого.
    # None — для tools/адаптеров, которым state не нужен (например, telegram).
    read_paths: dict[str, str] | None = None
    # Автоматически обнаруженные alias проектов для файлового чтения.
    project_aliases: dict[str, str] | None = None
    # Модель активной сессии — web_search использует её для поиска.
    model: str = ""
    # Учёт usage вложенных вызовов LLM (например, web_search).
    on_usage: Callable[[Usage], Any] | None = None
    task_id: str = ""
    # Снимок списка сообщений текущей сессии для search_history.
    history_messages: tuple[dict[str, Any], ...] | None = None


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    executor: ToolExecutor
    requires_approval: bool = False
    read_only: bool = False
    is_safe_call: SafeCheck | None = None

    def needs_approval(self, args: dict[str, Any]) -> bool:
        """Нужно ли подтверждение для этого конкретного вызова."""
        if not self.requires_approval:
            return False
        if self.is_safe_call is not None:
            try:
                if self.is_safe_call(args):
                    return False
            except Exception:  # nosec B110
                pass  # любая ошибка в проверке = требуем подтверждение
        return True

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Инструмент '{tool.name}' уже зарегистрирован")
        self._tools[tool.name] = tool

    def all(self) -> list[Tool]:
        """Все зарегистрированные инструменты (без привязки к режиму)."""
        return list(self._tools.values())

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def openai_schemas(self) -> list[dict[str, Any]]:
        """Схемы всех инструментов для LLM.

        Политика подтверждения задаётся каждым Tool отдельно
        (needs_approval), режимов доступа нет.
        """
        return [t.to_openai_schema() for t in self.all()]
