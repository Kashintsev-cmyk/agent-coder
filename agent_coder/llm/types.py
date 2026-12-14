"""Типы для LLM-слоя."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def format_cost(value: float) -> str:
    """Показать стоимость с максимальной точностью, без лишних нулей.

    0.0        → "0.0000 ₽"
    0.6126     → "0.6126 ₽"
    0.08491812 → "0.08491812 ₽"
    0.00001234 → "0.00001234 ₽"
    """
    if value == 0:
        return "0.0000 ₽"
    s = f"{value:.10f}".rstrip("0").rstrip(".")
    return f"{s} ₽"


@dataclass
class Usage:
    """Нормализованный usage из ответа RouterAI."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Токены рассуждений (completion_tokens_details.reasoning_tokens).
    # Claude через RouterAI всегда отдаёт 0 — тогда метрика не показывается.
    reasoning_tokens: int = 0
    # cost — float (не Decimal). Для UI и сумм до ~1e9 ₽ ошибка
    # < 1 копейки. Если однажды понадобится точная бухгалтерия
    # (биллинг, платёжка) — переходить на Decimal осознанно,
    # с миграцией JSON-сессий.
    cost: float = 0.0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cost=self.cost + other.cost,
        )

    def format_short(self) -> str:
        parts = [f"in {self.input_tokens} / out {self.output_tokens}"]
        if self.cache_read_tokens:
            parts.append(f"cache {self.cache_read_tokens}")
        if self.cache_write_tokens:
            parts.append(f"write {self.cache_write_tokens}")
        parts.append(format_cost(self.cost))
        return " · ".join(parts)


class LLMError(Exception):
    """Доменная ошибка LLM-слоя.

    retryable=False — повтор/ротация не помогут (402 insufficient balance,
    ошибки конфига). retryable=True — временный сбой (оставлено на будущее;
    сейчас retry делает client._with_retry на уровне HTTP-исключений).
    code — HTTP-код, если известен.
    """

    def __init__(
        self, message: str, *, retryable: bool = True, code: int | None = None
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.code = code


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    argument_error: str = ""


@dataclass
class AssistantMessage:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    # Текст рассуждений (chain-of-thought). В SDK такого поля нет: RouterAI
    # кладёт его в message.model_extra["reasoning"] (probe 2026-11-22).
    reasoning: str = ""


@dataclass
class ChatResponse:
    message: AssistantMessage
    usage: Usage
    raw: Any = None
    # B7: фактический провайдер ответа (top-level `provider` в теле RouterAI,
    # живой probe 2026-11-22: "BytePlus"). Пусто, если провайдер его не отдал.
    # Нужен для тарифа «время суток»: окна и ставка принадлежат конкретному
    # провайдеру, а цена /models — часто другому.
    provider: str = ""
    finish_reason: str = ""
