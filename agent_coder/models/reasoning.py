"""Правила reasoning, verbosity и service tier по моделям.

Данные (наборы моделей, дефолты, уровни) берутся из JSON через `data.py`.
Здесь — только логика выбора: порядок проверок сохранён из прежнего
`agent_coder/models.py`, golden-тест `tests/test_models_golden.py` его фиксирует.
"""

from __future__ import annotations

from agent_coder.models.data import (
    _REASONING_DEFAULTS,
    _SERVICE_TIERS,
    _VERBOSITY_DEFAULTS,
    ANTHROPIC_ADAPTIVE_REASONING_MODELS,
    DEFAULT_REASONING,
    DEFAULT_VERBOSITY,
    FAMILY_REASONING_LEVELS,
    GEMINI_REASONING_MODELS,
    GPT6_NO_NONE_MODELS,
    GPT6_REASONING_MODELS,
    REASONING_LEVELS,
    REASONING_NO_NONE_MODELS,
    REASONING_NONE_MODELS,
    SONNET_NO_MAX_MODELS,
    VERBOSITY_LEVELS,
    VERBOSITY_SETTINGS_LEVELS,
)
from agent_coder.models.lookup import find_model

__all__ = [
    "DEFAULT_REASONING",
    "DEFAULT_VERBOSITY",
    "REASONING_LEVELS",
    "VERBOSITY_LEVELS",
    "VERBOSITY_SETTINGS_LEVELS",
    "default_reasoning_for",
    "default_verbosity_for",
    "effective_service_tier",
    "reasoning_levels_for",
    "service_tiers_for",
    "verbosity_levels_for",
]


def default_reasoning_for(model_id: str) -> str:
    """Рекомендуемый reasoning для новой сессии или смены модели."""
    if model_id.startswith(("ollama/", "gigachat/")):
        return "none"
    if model_id in _REASONING_DEFAULTS:
        return _REASONING_DEFAULTS[model_id]
    if model_id in REASONING_NO_NONE_MODELS or model_id in GPT6_NO_NONE_MODELS:
        return "low"
    return DEFAULT_REASONING


def default_verbosity_for(model_id: str) -> str:
    """Рекомендуемая verbosity; пустая строка — параметр не отправлять."""
    return _VERBOSITY_DEFAULTS.get(model_id, "")


def service_tiers_for(model_id: str) -> tuple[str, ...]:
    """Тарифы RouterAI; не переносим нативные названия Anthropic."""
    if model_id.startswith(("ollama/", "gigachat/")):
        return ()
    if model_id in _SERVICE_TIERS:
        return _SERVICE_TIERS[model_id]
    if model_id in _REASONING_DEFAULTS:
        return ("default",)
    return ("default", "flex", "priority")


def effective_service_tier(
    model_id: str, session_tier: str = "", configured_tier: str = "default"
) -> str:
    """Допустимый override, затем явный дефолт профиля или конфигурации."""
    allowed = service_tiers_for(model_id)
    if session_tier in allowed:
        return session_tier
    if model_id not in _REASONING_DEFAULTS and configured_tier in allowed:
        return configured_tier
    return "default"


def verbosity_levels_for(model_id: str, supports_verbosity: bool) -> list[str]:
    """Уровни verbosity в UI для настроенных моделей и по каталогу."""
    if (
        model_id in ANTHROPIC_ADAPTIVE_REASONING_MODELS | GPT6_REASONING_MODELS
        or supports_verbosity
    ):
        return list(VERBOSITY_LEVELS)
    return []


def reasoning_levels_for(model_id: str, supports_effort: bool) -> list[str]:
    """Уровни reasoning, разрешённые для модели в UI.

    "none" показывается только там, где он проверен и принимается.
    Модели из REASONING_NO_NONE_MODELS получают список без "none":
    отправить им "none" нельзя (400), «выключено» = не отправлять параметр.
    """
    # 1. Явные reasoning_levels из info модели (SSOT из families/*.json).
    info = find_model(model_id)
    if info is not None and info.reasoning_levels:
        return list(info.reasoning_levels)
    for prefix, levels in FAMILY_REASONING_LEVELS.items():
        if model_id.startswith(prefix):
            return list(levels)
    if model_id in GEMINI_REASONING_MODELS:
        return ["low", "medium", "high", "xhigh", "max"]
    levels_out = list(REASONING_LEVELS)
    if model_id in SONNET_NO_MAX_MODELS and "max" in levels_out:
        levels_out.remove("max")
    if model_id in REASONING_NO_NONE_MODELS:
        levels_out = [level for level in levels_out if level != "none"]
    # Каталог RouterAI не отражает effort на endpoint'ах Claude 5.5,
    # но прямые запросы подтверждают уровни для этих моделей.
    if model_id in ANTHROPIC_ADAPTIVE_REASONING_MODELS:
        return ["low", "medium", "high", "xhigh", "max"]
    # Единый набор для GPT-6. `minimal` у Luna отвечает 400; `ultra` не включаем.
    if model_id in GPT6_REASONING_MODELS:
        gpt6 = ["none", "low", "medium", "high", "xhigh", "max"]
        if model_id in GPT6_NO_NONE_MODELS:
            gpt6 = [lvl for lvl in gpt6 if lvl != "none"]
        return gpt6
    if supports_effort:
        return levels_out
    # Каталог не подтверждает поддержку effort, но "none" проверен пробой —
    # оставляем единственный рабочий уровень.
    if model_id in REASONING_NONE_MODELS:
        return ["none"]
    return []
