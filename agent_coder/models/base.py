"""Базовые типы моделей: `ModelInfo`, capability-флаги, заглушка и бейджи.

Данные о конкретных моделях лежат в JSON (см. `agent_coder/models/data.py`
и `agent_coder/models/families/`). Этот модуль не содержит данных о моделях.

Разница между `reasoning` и `reasoning_effort`:
- `reasoning`        — модель умеет «думать» (chain-of-thought) вообще.
- `reasoning_effort` — модель принимает ГРАДАЦИЮ усилий (`none`..`ultra`).
  Инвариант: если `reasoning_effort=True`, то и `reasoning=True`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("agent_coder.models")


@dataclass(frozen=True)
class ModelInfo:
    """Описание одной модели RouterAI.

    Capability-флаги:
    - `vision`              — принимает `image_url` в messages.
    - `tools`               — умеет вызывать НАШИ инструменты (function calling).
    - `reasoning`           — умеет «думать» (chain-of-thought).
    - `reasoning_effort`    — принимает градацию усилий reasoning.
    - `web_search_builtin`  — встроенный web search у провайдера модели.
      Не путать с нашим инструментом `web_search`.
    """

    id: str
    name: str
    context: int
    reasoning: bool
    vision: bool = False
    tools: bool = True
    reasoning_effort: bool = False
    web_search_builtin: bool = False
    verbosity: bool = False
    description: str = ""  # краткое описание от RouterAI (RU)
    input_price: float = 0.0  # ₽ за 1M
    output_price: float = 0.0  # ₽ за 1M
    # Цена чтения из кэша / записи в кэш, ₽ за 1M. 0.0 — кэш не тарифицируется.
    cache_read_price: float = 0.0
    cache_write_price: float = 0.0
    # Long-context тир провайдера (prompt-threshold). Выше порога пересчитывается
    # ВСЯ ставка. None — данных нет; 0 — тира нет; >0 — порог в токенах.
    tier_threshold: int | None = None
    tier_input_factor: float = 1.0
    tier_output_factor: float = 1.0
    # Лимиты endpoint'а. 0 — неизвестен.
    endpoint_context_length: int = 0
    max_completion_tokens: int = 0
    max_prompt_tokens: int = 0
    max_output: int = 0
    max_output_tokens: int = 0
    # Поддерживаемые параметры API RouterAI (из /v1/models).
    supported_parameters: tuple[str, ...] = ()
    effort_levels: tuple[str, ...] = ()
    reasoning_levels: tuple[str, ...] = ()
    native_default_effort: str = ""
    thinking: dict[str, Any] = field(default_factory=dict)
    verbosity_maps_to: str = ""
    tool_choice_forced: bool | None = None
    cache_min_tokens: int = 0
    tier_cache_read_factor: float = 1.0
    price_usd_per_mtok: dict[str, Any] = field(default_factory=dict)
    price_currency: str = ""
    price_unit: str = ""
    data_retention: str = ""
    # Тариф «время суток»: (дни_utc | None, час_от, час_до, вход_x, выход_x,
    # база_провайдера_₽/1M). Множитель применяется только к своей базе.
    tod_windows: tuple[
        tuple[tuple[str, ...] | None, int, int, float, float, float], ...
    ] = ()
    # Ставки ВСЕХ провайдеров модели: provider -> (вход, выход, кэш-чтение) ₽/1M.
    provider_prices: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    tag: str = ""

    def __post_init__(self) -> None:
        if self.reasoning_effort and not self.reasoning:
            raise ValueError(
                f"ModelInfo {self.id!r}: reasoning_effort=True требует "
                "reasoning=True (градация без reasoning-режима невозможна)"
            )


# Набор известных capability-флагов (соответствуют полям ModelInfo).
CAPABILITIES: tuple[str, ...] = (
    "vision",
    "tools",
    "web_search_builtin",
    "reasoning",
    "reasoning_effort",
    "verbosity",
)


def feature_badges(m: ModelInfo | None) -> str:
    """Строка с эмодзи-бейджами возможностей модели.

    Порядок: 👁 vision, 🌐 web_search_builtin,
    ⚙/🧠 reasoning (⚙ если reasoning_effort), 🔧 tools. "" для None.
    """
    if m is None:
        return ""
    parts: list[str] = []
    if m.vision:
        parts.append("👁")
    if m.web_search_builtin:
        parts.append("🌐")
    if m.reasoning:
        parts.append("⚙" if m.reasoning_effort else "🧠")
    if m.tools:
        parts.append("🔧")
    return "".join(parts)


def _make_placeholder(model_id: str, *, warn: bool = True) -> ModelInfo:
    """Заглушка для id, которого нет в каталоге.

    Нужна, чтобы CURATED_MODEL_IDS из .env не роняло импорт при опечатке:
    модель попадёт в список с нулевыми метаданными и «безопасными» флагами.
    Используется `model_catalog.ModelCatalog`.
    """
    if warn:
        logger.warning(
            "Model %r не найдена в _FALLBACK_CATALOG — подставлен placeholder "
            "(нет метаданных и capability-флагов)",
            model_id,
        )
    return ModelInfo(
        id=model_id,
        name=model_id,
        context=0,
        reasoning=False,
        vision=False,
        tools=True,
        reasoning_effort=False,
        web_search_builtin=False,
        input_price=0.0,
        output_price=0.0,
        tag="unknown",
    )
