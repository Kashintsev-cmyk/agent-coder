"""Описание модели (`ModelInfo`) и аварийный снапшот-каталог моделей RouterAI.

Этот модуль — НЕ источник curated-списка. Единый источник правды о моделях —
`agent_coder.model_catalog.catalog` (цепочка fallback → cache → api).
Здесь остаются:

- `ModelInfo` — dataclass-схема метаданных одной модели;
- `_FALLBACK_CATALOG` — аварийный snapshot, который `model_catalog` использует,
  когда нет ни API, ни дискового кэша;
- `_make_placeholder`, `CAPABILITIES`, `REASONING_LEVELS`, `DEFAULT_REASONING`.

Какие модели показывать в UI и какая является дефолтной, определяет
`.env` (`CURATED_MODEL_IDS` и `DEFAULT_MODEL_ID`, см. `agent_coder.config`),
но доступ к ним идёт через `model_catalog.catalog` (методы `all()`/`get()`/
`default()`), а хелперы `find_model`/`get_model_name`/`supports`/
`capabilities` ниже делегируют туда.

Поле `pricing` — в рублях за 1M токенов (точные цены с routerai.ru).

Цены для моделей из `MODEL_IDS` синхронизированы с API и покрыты регрессом
`tests/test_fallback_prices.py`. Для моделей вне `MODEL_IDS` (доступны только
через ручной `/model`) цены в `_FALLBACK_CATALOG` могут устаревать — это
приемлемо: они не участвуют в бюджетах и рекомендациях, а при необходимости
подтягиваются из API-кэша `model_catalog`.

Разница между `reasoning` и `reasoning_effort`:
- `reasoning`        — модель умеет «думать» (chain-of-thought) вообще.
- `reasoning_effort` — модель принимает ГРАДАЦИЮ усилий (`none`..`ultra`),
  т.е. позволяет управлять глубиной размышлений. Инвариант: если
  `reasoning_effort=True`, то и `reasoning=True` (градация без самого
  reasoning-режима невозможна).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelInfo:
    """Описание одной модели RouterAI.

    Capability-флаги:
    - `vision`              — модель принимает `image_url` в messages
      (есть "image" в input_modalities: умеет смотреть картинки).
    - `tools`               — модель умеет вызывать НАШИ инструменты
      (function calling; поддерживает "tools" в supported_parameters).
    - `reasoning`           — модель умеет «думать» (chain-of-thought).
    - `reasoning_effort`    — модель принимает ГРАДАЦИЮ усилий reasoning
      ("reasoning_effort" в supported_parameters). Это отличие от простого
      `reasoning`: градация vs просто вкл-выкл. Инвариант: если True, то
      `reasoning` тоже True.
    - `web_search_builtin`  — у модели есть ВСТРОЕННЫЙ web search на стороне
      провайдера (`pricing.web_search` или "web_search_options" в params).
      Не путать с нашим инструментом `web_search`: `tools` — «может звать
      наши инструменты», `web_search_builtin` — «у модели есть свой поиск».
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
    # Цена чтения из кэша / записи в кэш, ₽ за 1M. 0.0 — кэш у модели не
    # тарифицируется (или RouterAI не отдал цену).
    cache_read_price: float = 0.0
    cache_write_price: float = 0.0
    # Long-context тир провайдера (RouterAI: variable_pricings,
    # type="prompt-threshold"). Выше порога пересчитывается ВСЯ ставка, а не
    # только превышение. Источник — /models/{id}/endpoints, в /models тиров нет.
    #   None  — данных нет (endpoints недоступны) → legacy-константы;
    #   0     — тира у модели нет (перепроверено по API);
    #   >0    — порог в токенах + множители для входа и выхода.
    tier_threshold: int | None = None
    tier_input_factor: float = 1.0
    tier_output_factor: float = 1.0
    # Лимит контекста endpoint (endpoints.context_length). 0 — неизвестен;
    # при маршрутизации учитывается минимум по доступным endpoint'ам.
    endpoint_context_length: int = 0
    # Лимит выхода провайдера (endpoints.max_completion_tokens). 0 — неизвестен.
    max_completion_tokens: int = 0
    # Лимит ВХОДА провайдера (endpoints.max_prompt_tokens). 0 — неизвестен.
    # Может быть меньше context_length: у gpt-6* context=1_050_000, а
    # max_prompt=922_000 — 128K зарезервировано под ответ.
    max_prompt_tokens: int = 0
    # Тариф «время суток» (RouterAI: variable_pricings, type="time-of-day").
    # Окно: (дни_utc | None, час_от, час_до, вход_множитель, выход_множитель,
    #        база_провайдера_₽/1M). None в днях = все дни; час_до=24 = до конца
    # суток. База нужна потому, что окна принадлежат КОНКРЕТНОМУ провайдеру
    # (BytePlus/DeepSeek/Alibaba), а цена в /models — часто другого
    # (в 2026-11-21 базы не совпали ни у одной из 8 моделей). Множитель
    # применяется только к своей базе, иначе получилась бы выдуманная цифра.
    tod_windows: tuple[
        tuple[tuple[str, ...] | None, int, int, float, float, float], ...
    ] = ()
    # B7: ставки ВСЕХ провайдеров модели из /models/{id}/endpoints:
    # provider_name -> (вход, выход, кэш-чтение) в ₽/1M.
    # Зачем: `input_price` выше — цена из /models, она принадлежит ОДНОМУ
    # провайдеру (часто не тому, кто отвечает). RouterAI кладёт фактического
    # провайдера в тело ответа (`provider`, probe 2026-11-22: BytePlus), и
    # только по этой карте можно взять ЕГО ставку. Окна `tod_windows`
    # сопоставляются с провайдером по базе (шестое поле окна).
    provider_prices: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    tag: str = ""

    def __post_init__(self) -> None:
        if self.reasoning_effort and not self.reasoning:
            raise ValueError(
                f"ModelInfo {self.id!r}: reasoning_effort=True требует "
                "reasoning=True (градация без reasoning-режима невозможна)"
            )


# Статический каталог (fallback): по одной записи на id. Здесь — ТОЛЬКО данные
# о моделях. Что показывать в UI — решает model_catalog.catalog (all()).
#
# Аварийный источник. Используется только когда model_catalog не смог получить
# данные ни из API, ни из кэша. Обновлять цены/context здесь не нужно — их
# тянет model_catalog при старте.
_FALLBACK_CATALOG: dict[str, ModelInfo] = {
    # --- Модели с явно заданными capability-флагами ---
    # --- Прочие ранее известные модели (сохранены, чтобы старые id остались
    # валидными, если пользователь вернёт их в CURATED_MODEL_IDS). ---
    "deepseek/deepseek-v4.1-flash-1017": ModelInfo(
        id="deepseek/deepseek-v4.1-flash-1017",
        name="DeepSeek V4.1 Flash",
        context=1_048_576,
        reasoning=True,
        vision=True,
        tools=True,
        # effort передаётся при reasoning_effort=True; фактическая поддержка
        # по endpoint'ам ограничена, см. /endpoints.
        reasoning_effort=True,
        web_search_builtin=False,
        input_price=12.05,
        output_price=15.07,
        cache_read_price=0.293833,
        # 0 = тиров нет (проверено по 49 endpoints). Legacy ×5 неприменим.
        tier_threshold=0,
        tag="chat_bot fast-tier",
    ),
    "anthropic/claude-haiku-5.5": ModelInfo(
        id="anthropic/claude-haiku-5.5",
        name="Claude Haiku 5.5",
        context=1_000_000,
        reasoning=True,
        vision=True,
        tools=True,
        # 2026-11-21: /endpoints — reasoning_effort 0/5. Агрегат /models врёт.
        reasoning_effort=True,
        web_search_builtin=True,
        verbosity=False,
        input_price=10.76,
        output_price=53.82,
        cache_read_price=1.068484,
        # prompt-threshold >100K: вход и выход ×5.
        tier_threshold=100_000,
        tier_input_factor=5.0,
        tier_output_factor=5.0,
        tag="chat_bot fast-tier; summary",
    ),
    "anthropic/claude-sonnet-5.5": ModelInfo(
        id="anthropic/claude-sonnet-5.5",
        name="Claude Sonnet 5.5",
        context=1_000_000,
        reasoning=True,
        vision=True,
        tools=True,
        # 2026-11-21: /endpoints — reasoning_effort 0/5. Агрегат /models врёт.
        reasoning_effort=True,
        web_search_builtin=True,
        verbosity=True,
        input_price=215.26,
        output_price=1076.32,
        cache_read_price=10.684843,
        # 0 = тиров нет (проверено по 5 endpoints).
        tier_threshold=0,
        tag="chat_bot balanced-tier",
    ),
    "anthropic/claude-opus-5.5": ModelInfo(
        id="anthropic/claude-opus-5.5",
        name="Claude Opus 5.5",
        context=1_000_000,
        reasoning=True,
        vision=True,
        tools=True,
        # 2026-11-21: /endpoints — reasoning_effort 0/6. Агрегат /models врёт.
        reasoning_effort=True,
        web_search_builtin=True,
        verbosity=True,
        input_price=430.53,
        output_price=2152.64,
        cache_read_price=21.369686,
        # 0 = тиров нет (проверено по 6 endpoints).
        tier_threshold=0,
        tag="chat_bot premium-tier",
    ),
    # 2026-11-03: дешёвые fallback'и из каталога RouterAI (probe OK).
    "openai/gpt-6-luna": ModelInfo(
        id="openai/gpt-6-luna",
        name="OpenAI GPT-6 Luna",
        context=1_050_000,
        reasoning=False,
        vision=False,
        tools=True,
        reasoning_effort=False,
        web_search_builtin=False,
        verbosity=False,
        input_price=10.76,
        output_price=53.82,
        cache_read_price=1.068484,
        tag="plan fallback (drop-in Haiku)",
    ),
    "anthropic/claude-fable-5.2": ModelInfo(
        id="anthropic/claude-fable-5.2",
        name="Claude Fable 5.2",
        context=1_000_000,
        reasoning=True,
        vision=True,
        tools=True,
        reasoning_effort=True,
        web_search_builtin=False,
        input_price=861.05,
        output_price=4305.27,
        tag="флагман",
    ),
    "openai/gpt-6.2-sol": ModelInfo(
        id="openai/gpt-6.2-sol",
        name="GPT-6.2 Sol",
        context=1_050_000,
        reasoning=True,
        vision=True,
        tools=True,
        reasoning_effort=True,
        web_search_builtin=False,
        input_price=215.26,
        output_price=1076.32,
        tag="дефолт",
    ),
    "google/gemini-4-neon": ModelInfo(
        id="google/gemini-4-neon",
        name="Gemini 4 Neon",
        context=1_048_576,
        reasoning=True,
        vision=True,
        tools=True,
        reasoning_effort=True,
        web_search_builtin=False,
        input_price=322.90,
        output_price=1614.48,
        tag="кандидат (тест)",
    ),
    "google/gemini-4-hydrogen": ModelInfo(
        id="google/gemini-4-hydrogen",
        name="Gemini 4 Hydrogen",
        context=1_048_576,
        reasoning=True,
        vision=True,
        tools=True,
        reasoning_effort=True,
        web_search_builtin=False,
        input_price=161.45,
        output_price=807.24,
        tag="кандидат (тест)",
    ),
}

# Per-model sampling-профили. Sampling не задан — провайдерские дефолты.
# Пустой {} = не отправлять sampling вообще (закрытые reasoning-модели).
# Claude 4.7+ / API 2026-10-21: temperature/top_p/top_k дают 400; то же для GPT-6.
# Baseline reasoning намеренно НЕ задан: все настройки выключены по умолчанию.
# Legacy IDs сохранены для существующих сессий и ручного /model.
MODEL_PROFILES: dict[str, dict[str, Any]] = {
    "google/gemini-4-neon": {},
    "google/gemini-4-hydrogen": {},
    "openai/gpt-6.2-sol": {},
    "anthropic/claude-fable-5.2": {},
    "deepseek/deepseek-v4.1-flash-1017": {},
    "anthropic/claude-haiku-5.5": {},
    "openai/gpt-6-luna": {},
    "anthropic/claude-sonnet-5.5": {},
    "anthropic/claude-opus-5.5": {},
}

# Порядок авто-выбора (resolve берёт первую влезающую модель). Единый источник
# для config.CURATED_MODEL_IDS; ID должны быть в _FALLBACK_CATALOG и MODEL_PROFILES.
CURATED_ORDER: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash-1017",
    "openai/gpt-6.2-sol",
    "anthropic/claude-fable-5.2",
    "anthropic/claude-haiku-5.5",
    "openai/gpt-6-luna",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
    "google/gemini-4-neon",
    "google/gemini-4-hydrogen",
)

# Модели, которые больше не в CURATED_ORDER, но нужны для сохранённых сессий
# и ручного /model. Добавлять сюда только с комментарием почему.
LEGACY_IDS: frozenset[str] = frozenset(
    {
        # IDs previously exposed in the curated selector; retain for saved sessions.
        "deepseek/deepseek-v4.1-flash",
        "qwen/qwen3.7-flash",
        "z-ai/glm-5.3-flash",
        "mistralai/mistral-nemo",
        "openai/gpt-6-luna",
        "anthropic/claude-haiku-4.5",
        "anthropic/claude-sonnet-4.6",
        "anthropic/claude-sonnet-5.5",
        "deepseek/deepseek-v4-flash",
        "deepseek/deepseek-v4-pro",
        "google/gemini-2.5-flash",
        "google/gemini-4-argon",
        "moonshotai/kimi-k2.7-code",
        "openai/gpt-6.2-sol",
        # pro-варианты оставлены в каталоге для ручного /model и старых сессий.
        "openai/gpt-6-luna-pro",
        "openai/gpt-6.1-terra-pro",
        "openai/gpt-6.2-sol-pro",
        "qwen/qwen3-coder-next",
        "x-ai/grok-4.20",
        "z-ai/glm-5.3",
    }
)

# RouterAI model ID, для которых reasoning_effort проверен прямым запросом.
# Агрегат /models и пересечение /endpoints могут быть неполными.
_REASONING_EFFORT_OVERRIDES: frozenset[str] = frozenset(
    {
        "deepseek/deepseek-v4.1-flash-1017",
    }
)


def get_profile(model_id: str) -> dict[str, Any] | None:
    """Профиль модели или None, если модели нет в MODEL_PROFILES.

    - dict (возможно пустой) — профиль авторитетен для sampling-параметров.
    - None — модель вне реестра: вызывающий использует legacy-поведение.

    Возвращается копия: мутация не задевает глобальный MODEL_PROFILES.
    """
    profile = MODEL_PROFILES.get(model_id)
    return dict(profile) if profile is not None else None


def _make_placeholder(model_id: str, *, warn: bool = True) -> ModelInfo:
    """Заглушка для id, которого нет в `_FALLBACK_CATALOG`.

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


def find_model(model_id: str) -> ModelInfo | None:
    """Модель по id из ``model_catalog.catalog`` (fallback → cache → api)."""
    from agent_coder.model_catalog import catalog

    return catalog.get(model_id)


def get_model_name(model_id: str) -> str:
    """Имя модели из ``model_catalog.catalog`` или сам id, если нет."""
    from agent_coder.model_catalog import catalog

    m = catalog.get(model_id)
    return m.name if m else model_id


# Набор известных capability-флагов (соответствуют полям ModelInfo).
CAPABILITIES: tuple[str, ...] = (
    "vision",
    "tools",
    "web_search_builtin",
    "reasoning",
    "reasoning_effort",
    "verbosity",
)


def supports(model_id: str, cap: str) -> bool:
    """Вернёт True, если у модели с данным id включён флаг cap.

    Источник данных — ``model_catalog.catalog`` (fallback → cache → api).
    cap ∈ {"vision", "tools", "web_search_builtin", "reasoning",
    "reasoning_effort"}.
    Для НЕизвестной модели (нет в каталоге) — False.
    Неизвестный cap → ValueError.
    """
    from agent_coder.model_catalog import catalog

    if cap not in CAPABILITIES:
        raise ValueError(f"unknown capability: {cap!r}")
    m = catalog.get(model_id)
    if m is None:
        return False
    return bool(getattr(m, cap))


def capabilities(model_id: str) -> list[str]:
    """Вернёт отсортированный список включённых capability-имён для модели.

    Источник данных — ``model_catalog.catalog`` (fallback → cache → api).
    Для неизвестной модели — пустой список.
    """
    from agent_coder.model_catalog import catalog

    if catalog.get(model_id) is None:
        return []
    return sorted(c for c in CAPABILITIES if supports(model_id, c))


# Полный набор уровней reasoning, который принимает routerai
def feature_badges(m: ModelInfo | None) -> str:
    """Строка с эмодзи-бейджами возможностей модели.

    Порядок: 👁 vision, 🌐 web_search_builtin,
    ⚙/🧠 reasoning (⚙ если reasoning_effort),
    🔧 tools. Возвращает "" для None.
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


# Градации reasoning, известные API. "minimal" в списке НЕТ: живой probe
# 2026-11-22 показал HTTP 400 у gpt-6-luna ("minimal" не поддержан
# GPT-5.1-семейством) — предлагать уровень, который ломает запрос, нельзя.
REASONING_LEVELS = [
    "none",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
]

# Политика по умолчанию: reasoning ВЫКЛЮЧЕН. Провайдер не должен сам
# выбирать уровень рассуждений — это прямая статья расходов (замер
# 2026-11-22: DeepSeek flash без параметров тратил 18 reasoning-токенов,
# с effort=none — 0, стоимость падала в 5 раз). Включает только
# пользователь через /reasoning или меню сессии.
DEFAULT_REASONING = "none"

# У этих Claude 5.5 reasoning обязателен или `none` не является
# подтверждённым способом его отключить. Поддерживаемые RouterAI уровни:
# low, medium, high, xhigh, max.
ANTHROPIC_ADAPTIVE_REASONING_MODELS = frozenset(
    {
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
        "anthropic/claude-fable-5.2",
    }
)

# Gemini 4 Neon/Hydrogen: reasoning_effort в API нестабилен (Neon — нет,
# Hydrogen — да). Включаем принудительно, как для GPT-6.
GEMINI_REASONING_MODELS = frozenset(
    {
        "google/gemini-4-neon",
        "google/gemini-4-hydrogen",
    }
)

GPT6_REASONING_MODELS = frozenset(
    {
        "openai/gpt-6-luna",
        "openai/gpt-6.2-sol",
    }
)

# GPT-6 модели, которые НЕ принимают reasoning_effort="none" (400).
# Probe 2026-12-08: openai/gpt-6.1-sol + none → RouterAI вернул {"error": ...}.
# Для них «выключено» = минимальный уровень low.
GPT6_NO_NONE_MODELS = frozenset({"openai/gpt-6.2-sol"})


_REASONING_DEFAULTS = {
    "anthropic/claude-fable-5.2": "high",
    "anthropic/claude-opus-5.5": "high",
    "anthropic/claude-sonnet-5.5": "high",
    "anthropic/claude-haiku-5.5": "low",
    "openai/gpt-6.2-sol": "high",
    "openai/gpt-6-luna": "low",
    "deepseek/deepseek-v4.1-flash-1017": "low",
    "google/gemini-4-neon": "high",
    "google/gemini-4-hydrogen": "high",
}


def default_reasoning_for(model_id: str) -> str:
    """Рекомендуемый reasoning для новой сессии или смены модели."""
    if model_id in _REASONING_DEFAULTS:
        return _REASONING_DEFAULTS[model_id]
    if model_id in REASONING_NO_NONE_MODELS or model_id in GPT6_NO_NONE_MODELS:
        return "low"
    return DEFAULT_REASONING


def default_verbosity_for(model_id: str) -> str:
    """Рекомендуемая verbosity; пустая строка — параметр не отправлять."""
    if model_id in {"openai/gpt-6.2-sol", "openai/gpt-6-luna"}:
        return "low"
    return ""


def service_tiers_for(model_id: str) -> tuple[str, ...]:
    """Тарифы RouterAI; не переносим нативные названия Anthropic."""
    if model_id == "openai/gpt-6-luna":
        return ("default", "flex")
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


# Модели, где reasoning_effort="none" проверен прямым запросом к RouterAI
# и реально выключает рассуждения. Источник: probe 2026-11-22
# (scripts/reasoning_probe.py).
#   deepseek/deepseek-v4.1-flash-1017 — 18 → 0 reasoning-токенов;
#   deepseek/deepseek-v4-pro-0813    — тот же upstream-класс;
#   openai/gpt-6-luna                — 13 → 0 reasoning-токенов.
# Это best effort: другой endpoint той же модели может повести себя иначе.
REASONING_NONE_MODELS = frozenset(
    {
        "deepseek/deepseek-v4.1-flash-1017",
        "deepseek/deepseek-v4-pro-0813",
        "openai/gpt-6-luna",
    }
)

# Модели, которые НЕ принимают "none" и отвечают 400. Для них «выключено»
# выражается отсутствием параметра: reasoning остаётся на дефолте
# провайдера. Probe 2026-11-22, точный ответ API:
#   Invalid value for reasoning_effort on model "anthropic/claude-haiku-5.5":
#   "none". Supported values are: low, medium, high, xhigh, max.
REASONING_NO_NONE_MODELS = frozenset(
    {
        "google/gemini-4-neon",
        "google/gemini-4-hydrogen",
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
    }
)


DEEPSEEK_REASONING_LEVELS = ["none", "low", "high", "max"]
# Sonnet 5.5: max хуже high (46.2% vs 52.1%) и 3-5x дороже — скрываем
SONNET_NO_MAX_MODELS = frozenset({"anthropic/claude-sonnet-5.5"})


def reasoning_levels_for(model_id: str, supports_effort: bool) -> list[str]:
    """Уровни reasoning, разрешённые для модели в UI.

    "none" показывается только там, где он проверен и принимается.
    Модели из REASONING_NO_NONE_MODELS получают список без "none":
    отправить им "none" нельзя (400), «выключено» = не отправлять параметр.
    """
    if model_id.startswith("deepseek/"):
        return list(DEEPSEEK_REASONING_LEVELS)
    if model_id in GEMINI_REASONING_MODELS:
        return ["low", "medium", "high", "xhigh", "max"]
    levels = list(REASONING_LEVELS)
    if model_id in SONNET_NO_MAX_MODELS and "max" in levels:
        levels.remove("max")
    if model_id in REASONING_NO_NONE_MODELS:
        levels = [level for level in levels if level != "none"]
    # Каталог RouterAI не отражает effort на endpoint'ах Claude 5.5,
    # но прямые запросы подтверждают уровни для этих моделей.
    if model_id in ANTHROPIC_ADAPTIVE_REASONING_MODELS:
        return ["low", "medium", "high", "xhigh", "max"]
    # Единый набор для GPT-6 Luna/Terra/Sol. `minimal` у Luna отвечает 400;
    # `ultra` не включаем. Для Terra/Sol используется единый UI без live-пробы.
    if model_id in GPT6_REASONING_MODELS:
        gpt6 = ["none", "low", "medium", "high", "xhigh", "max"]
        if model_id in GPT6_NO_NONE_MODELS:
            gpt6 = [lvl for lvl in gpt6 if lvl != "none"]
        return gpt6
    if supports_effort:
        return levels
    # Каталог не подтверждает поддержку effort, но "none" проверен пробой —
    # оставляем единственный рабочий уровень.
    if model_id in REASONING_NONE_MODELS:
        return ["none"]
    return []


# Полный список уровней, поддерживаемых моделями.
VERBOSITY_LEVELS = ["low", "medium", "high", "xhigh", "max"]
# Уровни, доступные пользователю в настройках сессии.
VERBOSITY_SETTINGS_LEVELS = ["low", "medium", "high"]
DEFAULT_VERBOSITY = "medium"
