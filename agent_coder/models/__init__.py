"""Реестр моделей RouterAI.

Структура:
- `base.py`      — `ModelInfo`, `CAPABILITIES`, `feature_badges`, `_make_placeholder`;
- `data.py`      — загрузка и проверка JSON (`common.json`, `families/*.json`);
- `reasoning.py` — правила reasoning / verbosity / service tier;
- `lookup.py`    — поиск через `model_catalog.catalog`.

Пакет реэкспортирует все прежние имена `agent_coder.models`, поэтому импорты
в остальном коде не меняются.
"""

from __future__ import annotations

from agent_coder.models.base import (
    CAPABILITIES,
    ModelInfo,
    _make_placeholder,
    feature_badges,
)
from agent_coder.models.data import (
    _FALLBACK_CATALOG,
    _REASONING_DEFAULTS,
    _REASONING_EFFORT_OVERRIDES,
    _SERVICE_TIERS,
    _VERBOSITY_DEFAULTS,
    ANTHROPIC_ADAPTIVE_REASONING_MODELS,
    CURATED_ORDER,
    DEFAULT_MODEL_ID,
    DEFAULT_REASONING,
    DEFAULT_VERBOSITY,
    FAMILY_REASONING_LEVELS,
    GEMINI_REASONING_MODELS,
    GPT6_NO_NONE_MODELS,
    GPT6_REASONING_MODELS,
    LEGACY_IDS,
    MODEL_HISTORY_TOKEN_LIMIT_DEFAULTS,
    MODEL_MODE_FIT,
    MODEL_PROFILES,
    NO_FORCED_TOOL_CHOICE_MODELS,
    NO_SAMPLING_PARAMS_MODELS,
    OFF_ONLY_WITH_EFFORT_UP_TO_HIGH_MODELS,
    OFF_VIA_BETWEEN_TOOLS_MODELS,
    REASONING_LEVELS,
    REASONING_NO_NONE_MODELS,
    REASONING_NONE_MODELS,
    RECOMMENDED_MODEL_BY_MODE,
    SONNET_NO_MAX_MODELS,
    SUMMARY_MODELS,
    VERBOSITY_LEVELS,
    VERBOSITY_SETTINGS_LEVELS,
    get_profile,
)
from agent_coder.models.lookup import (
    capabilities,
    find_model,
    get_model_name,
    supports,
)
from agent_coder.models.reasoning import (
    default_reasoning_for,
    default_verbosity_for,
    effective_service_tier,
    reasoning_levels_for,
    service_tiers_for,
    verbosity_levels_for,
)

DEEPSEEK_REASONING_LEVELS: list[str] = list(FAMILY_REASONING_LEVELS["deepseek/"])

__all__ = [
    "ANTHROPIC_ADAPTIVE_REASONING_MODELS",
    "CAPABILITIES",
    "CURATED_ORDER",
    "DEEPSEEK_REASONING_LEVELS",
    "DEFAULT_MODEL_ID",
    "DEFAULT_REASONING",
    "DEFAULT_VERBOSITY",
    "FAMILY_REASONING_LEVELS",
    "GEMINI_REASONING_MODELS",
    "GPT6_NO_NONE_MODELS",
    "GPT6_REASONING_MODELS",
    "LEGACY_IDS",
    "MODEL_HISTORY_TOKEN_LIMIT_DEFAULTS",
    "MODEL_MODE_FIT",
    "MODEL_PROFILES",
    "NO_FORCED_TOOL_CHOICE_MODELS",
    "NO_SAMPLING_PARAMS_MODELS",
    "OFF_ONLY_WITH_EFFORT_UP_TO_HIGH_MODELS",
    "OFF_VIA_BETWEEN_TOOLS_MODELS",
    "RECOMMENDED_MODEL_BY_MODE",
    "REASONING_LEVELS",
    "REASONING_NONE_MODELS",
    "REASONING_NO_NONE_MODELS",
    "SONNET_NO_MAX_MODELS",
    "SUMMARY_MODELS",
    "VERBOSITY_LEVELS",
    "VERBOSITY_SETTINGS_LEVELS",
    "ModelInfo",
    "_FALLBACK_CATALOG",
    "_REASONING_DEFAULTS",
    "_REASONING_EFFORT_OVERRIDES",
    "_SERVICE_TIERS",
    "_VERBOSITY_DEFAULTS",
    "_make_placeholder",
    "capabilities",
    "default_reasoning_for",
    "default_verbosity_for",
    "effective_service_tier",
    "feature_badges",
    "find_model",
    "get_model_name",
    "get_profile",
    "reasoning_levels_for",
    "service_tiers_for",
    "supports",
    "verbosity_levels_for",
]
