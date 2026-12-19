"""Сжатие истории сессии через LLM.

Вызывается из loop.py при превышении безопасного порога контекста.
Порог учитывает физическое окно, ценовой тир и ручные ограничения.
Маршруты компрессии: Haiku → Haiku, Luna → Luna, Sol → Luna.
Исходные сообщения сохраняются в архиве.

Защиты от деградации:
  - предыдущее резюме не пересуммаризуется «в общей куче», а передаётся
    модели отдельно с инструкцией его обновить (сохранить факты);
  - если сжимаемая часть — малая доля истории (огромный recent-блок),
    сжатие пропускается: оно почти не сэкономит и запустит цикл
    «резюме от резюме»;
  - после повторных сбоев LLM — cooldown, чтобы не дёргать суммаризацию
    на каждой итерации.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_coder import models as _models
from agent_coder.agent import tool_extract
from agent_coder.agent.session import content_to_text
from agent_coder.config import config

logger = logging.getLogger(__name__)

MIN_RECENT = 6  # сколько последних сообщений оставить как есть
MIN_TOTAL = 10  # минимум сообщений для запуска сжатия
# Если старая часть — меньше этой доли истории, сжатие неэффективно.
MIN_OLD_SHARE = 0.2

# Retry при context-length (400 от провайдера на промпте суммаризатора):
# дропаем старейшие API-раунды, как Claude Code truncateHeadForPTLRetry.
# Assistant + его tool-результаты — атомарная группа, рвать нельзя
# (tool_call без tool_result = 400). До 3 попыток.
_PTL_MAX_RETRIES = 3
_PTL_DROP_FRACTION = 0.2  # 20% раундов за retry (fallback Claude Code)

_CONTEXT_LENGTH_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "max context",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "exceeds the model",
    "reduce the length",
    "request too large",
)


def _is_context_length_error(exc: Exception) -> bool:
    """400 «слишком длинный промпт»? Провайдеры не дают структурированный код."""
    text = str(exc).lower()
    return any(m in text for m in _CONTEXT_LENGTH_MARKERS)


def _drop_oldest_api_round(
    old: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """Дропнуть старейшие API-раунды (assistant + tool-результаты).

    Группы атомарны: assistant с tool_calls + все его tool-результаты
    уходят вместе (иначе провайдер вернёт 400 «tool_call без ответа»).
    Возвращает новый список или None, если дропать нечего (<2 раундов
    — последний не трогаем, он recent-контекст).
    """
    if len(old) <= 1:
        return None
    rounds: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for m in old:
        if m.get("role") == "assistant" and current:
            rounds.append(current)
            current = [m]
        else:
            current.append(m)
    if current:
        rounds.append(current)
    # Требуем >=2 assistant-циклов: иначе после дропа останется один
    # «осиротевший» assistant(tool_calls)+tool без user-контекста задачи.
    assistant_rounds = sum(
        1 for r in rounds if any(m.get("role") == "assistant" for m in r)
    )
    if assistant_rounds < 2:
        return None
    drop_n = max(1, round(len(rounds) * _PTL_DROP_FRACTION))
    if drop_n >= len(rounds):
        return None
    kept = rounds[drop_n:]
    return [m for r in kept for m in r]


# Аварийный режим: если total >> soft_limit, а old всё равно мал (огромный
# recent-блок), обычная защита MIN_OLD_SHARE блокирует единственное спасение —
# old будет копиться, пока не упрёмся. Сжимаем принудительно, но только если
# в old есть что сжимать (>= EMERGENCY_MIN_OLD_TOKENS) — иначе «резюме от
# резюме» ради нулевой экономии.
EMERGENCY_SOFT_FACTOR = 2.0
EMERGENCY_MIN_OLD_TOKENS = 3000

# Cooldown после неудачных вызовов суммаризации.
_COOLDOWN_SECONDS = 600.0
_MAX_FAIL_STREAK = 2
_fail_streak: dict[str, int] = {}
_fail_until: dict[str, float] = {}

# Long-context тир: выше порога провайдер пересчитывает ВСЮ ставку за 1M
# (не только превышение). Реальные значения теперь приходят из
# /models/{id}/endpoints → ModelInfo.tier_* (см. docs/ROUTERAI_API.md):
# haiku-5.5 >100K ×5, gpt-6* >272K вход ×2 / выход ×1.5, у deepseek и
# claude-sonnet/opus тиров нет вовсе.
#
# Эти две константы — legacy-fallback ТОЛЬКО для моделей, по которым
# endpoints получить не удалось (tier_threshold is None). Значения
# откалиброваны под haiku — самый частый случай (SUMMARY_MODEL). 90K =
# 0.9 × TIER_THRESHOLD — запас под эвристику estimate_tokens (ratio
# провайдер/эвристика 0.31..1.85). См. 43ce75b.
TIER_THRESHOLD_TOKENS = 100_000
TIER_FACTOR = 5.0

# Зазор между окном суммаризатора и порогом сжатия. При <1.25 old-блок
# вплотную подходит к context сумаризатора: 400 context-length на живом
# сжатии (после успешного config.validate()) — падение в рантайме.
SUMMARY_MIN_CONTEXT_RATIO = 1.25


@dataclass
class CompressionResult:
    """Итог сжатия — для лога в UI.

    tokens_before/tokens_after — оценка в шкале провайдера: estimate_tokens
    (кириллица/2 + латиница/4) умножается на последний измеренный коэффициент
    last_input_tokens / last_estimate_tokens. Без факта (новая сессия, сразу
    после сжатия) — коэффициент 1.0. Сырая эвристика систематически занижает
    в ~1.9 раза (сессия 5c0c230d: «41k» при факте ~79k), поэтому в сообщение
    в Telegram идёт калиброванное значение. Точной токенизации всё равно нет,
    а реальный usage после сжатия ещё не измерен (следующий запрос впереди).
    """

    messages_before: int
    messages_after: int
    tokens_before: int
    tokens_after: int
    summary_count: int
    # Стоимость summary-вызова: usage.cost провайдера либо оценка по каталогу.
    # Расчётная стоимость не добавляется к фактическому total_usage.cost.
    cost: float = 0.0
    # Настроенный порог для session.model (включая per-model override).
    # Отдельно от tokens_before: последнее — оценка размера истории.
    compression_threshold: int = 0


def model_price(
    model_id: str,
    tokens: int,
    *,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    when: Any = None,
    provider: str = "",
) -> float:
    """Оценить стоимость в ₽ с учётом cache, long-context тира и «времени суток».

    ``cache_read_tokens`` и ``cache_write_tokens`` — части ``tokens``, а не
    дополнительные токены. Порог long-context проверяется по полному input;
    при превышении вход и выход умножаются на свои множители тира
    (у gpt-6* вход ×2, а выход только ×1.5 — поэтому множители раздельные).
    Если отдельный cache-тариф неизвестен, для этой части используется
    обычная input-цена. Модель без input-цены даёт 0.0.

    ``when`` — момент UTC для тарифа «время суток» (по умолчанию текущий).
    Передаётся явно в тестах.

    ``provider`` — фактический провайдер, ответивший на запрос (B7: top-level
    ``provider`` в теле ответа RouterAI). Если он известен и есть в
    ``ModelInfo.provider_prices``, считаем по ЕГО ставке и его окнам: цена
    ``/models`` принадлежит другому провайдеру, и без этого тариф по времени
    суток не применялся вовсе.
    """
    from agent_coder.model_catalog import catalog

    m = catalog.get(model_id)
    if m is None:
        return 0.0

    rate = _provider_rate(m, provider)
    if rate is not None:
        in_price, out_price, cache_read_price = rate
    else:
        in_price, out_price = m.input_price, m.output_price
        cache_read_price = m.cache_read_price
    if in_price <= 0 and out_price <= 0:
        return 0.0

    # Защищаем остаток prompt от отрицательного значения при неполных или
    # неконсистентных usage-метаданных провайдера.
    cached_read = min(max(cache_read_tokens, 0), max(tokens, 0))
    cached_write = min(max(cache_write_tokens, 0), max(tokens - cached_read, 0))
    uncached = max(tokens - cached_read - cached_write, 0)
    read_price = cache_read_price or in_price
    # В endpoints нет отдельной ставки записи в кэш — считаем по обычному
    # входу ЭТОГО провайдера. Брать cache_write_price из /models нельзя:
    # он принадлежит другому провайдеру (та же причина, что в B7).
    write_price = in_price if rate is not None else m.cache_write_price or in_price
    input_cost = (
        uncached * in_price + cached_read * read_price + cached_write * write_price
    )
    output_cost = output_tokens * out_price

    in_factor, out_factor = _tier_factors(m, tokens)
    tod_in, tod_out = _tod_factors(m, when, provider=provider)
    return (input_cost * in_factor * tod_in + output_cost * out_factor * tod_out) / 1e6


def _provider_rate(m: Any, provider: str) -> tuple[float, float, float] | None:
    """Ставка провайдера ``(вход, выход, кэш-чтение)`` в ₽/1M, либо ``None``.

    ``None`` означает «считать по цене /models»: провайдер не передан, не
    отвечал (пустая строка) или его нет в карте ставок модели.
    """
    if not provider:
        return None
    prices = getattr(m, "provider_prices", None) or {}
    entry = prices.get(provider)
    if not entry:
        return None
    try:
        return float(entry[0]), float(entry[1]), float(entry[2])
    except (TypeError, ValueError, IndexError):
        return None


def _tod_factors(m: Any, when: Any = None, provider: str = "") -> tuple[float, float]:
    """Множители тарифа «время суток» для момента ``when`` (UTC).

    RouterAI отдаёт у части провайдеров ``variable_pricings``
    type=``time-of-day``: ночью и в выходные ставка ниже, в пиковые часы —
    выше. Множители (0.5..2.0) считаются от базы ТОГО провайдера, которому
    принадлежит окно.

    ``provider`` — фактический провайдер ответа (B7). Когда он известен и есть
    в ``ModelInfo.provider_prices``, база окна сверяется с ЕГО ставкой, и
    множитель наконец применяется. Без провайдера остаётся прежнее поведение:
    сверка с ценой ``/models``, которая принадлежит одному конкретному
    провайдеру — на 2026-11-21 она не совпадала с окнами ни у одной из 8
    curated-моделей, поэтому возвращалось 1.0. Применять чужие множители к
    чужой ставке нельзя: лучше плоская цена, чем выдуманная.
    """
    if not m.tod_windows:
        return 1.0, 1.0
    if when is None:
        when = datetime.now(UTC)
    base_price = m.input_price
    if provider:
        rate = _provider_rate(m, provider)
        if rate is None:
            # Провайдер известен, но его ставки в каталоге нет — сверять окна
            # не с чем.
            return 1.0, 1.0
        base_price = rate[0]
    day = when.strftime("%A").lower()
    hour = when.hour
    for days, h_from, h_to, in_f, out_f, base in m.tod_windows:
        if days is not None and day not in days:
            continue
        if not (h_from <= hour < h_to):
            continue
        if base <= 0 or abs(base - base_price) > max(1e-9, base_price * 1e-6):
            return 1.0, 1.0
        return in_f, out_f
    return 1.0, 1.0


def _tier_factors(m: Any, tokens: int) -> tuple[float, float]:
    """Множители long-context тира для ``tokens`` входа.

    ``tier_threshold`` — три состояния (см. ``ModelInfo``):
      * ``None`` — endpoints не получены, данных нет → legacy-пара
        ``TIER_THRESHOLD_TOKENS``/``TIER_FACTOR`` (откалибрована под haiku).
      * ``0`` — проверено по API: тира у модели нет.
      * ``>0`` — порог; выше него вход ×``tier_input_factor``,
        выход ×``tier_output_factor``.
    """
    if m.tier_threshold is None:
        if tokens > TIER_THRESHOLD_TOKENS:
            return TIER_FACTOR, TIER_FACTOR
        return 1.0, 1.0
    if m.tier_threshold and tokens > m.tier_threshold:
        return m.tier_input_factor, m.tier_output_factor
    return 1.0, 1.0


def summary_model_problem(
    model_id: str | None = None, *, soft: int | None = None
) -> str | None:
    """Почему суммаризатор непригоден при текущем MAX_HISTORY_TOKENS.

    ``None`` — всё в порядке. Иначе — текст проблемы для config.validate()
    и лога. Проверяем то, что реально ломает сжатие в рантайме:
    неизвестная модель (нулевой context/цены → платное сжатие не считается
    и не диагностируется) и нехватка окна под сжимаемый блок.
    """
    from agent_coder.model_catalog import catalog

    mid = config.SUMMARY_MODEL if model_id is None else model_id
    if not mid:
        return "SUMMARY_MODEL пуст"
    m = catalog.get(mid)
    if m is None or not m.context or m.input_price <= 0:
        return (
            f"SUMMARY_MODEL={mid!r} нет в каталоге моделей или у неё нулевые "
            f"context/цена — сжатие истории работать не будет"
        )
    limit = soft if soft is not None else config.MAX_HISTORY_TOKENS
    # old при сжатии доходит до всего soft-лимита (recent может быть
    # маленьким). Нужен запас: ctx суммаризатора >= soft * SUMMARY_MIN_CONTEXT_RATIO.
    need = int(limit * SUMMARY_MIN_CONTEXT_RATIO)
    if m.context < need:
        return (
            f"SUMMARY_MODEL={mid!r}: context={m.context}, а MAX_HISTORY_TOKENS="
            f"{limit} требует минимум {need} "
            f"(×{SUMMARY_MIN_CONTEXT_RATIO}) — сжатие упрётся в context-length"
        )
    return None


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Оценка токенов по длине текста с учётом алфавита.

    Точного tokenizer'а нет (модели разные, тащить его ради строки в
    логе не стоит). Оценка нужна для информационного сообщения и
    эвристики MIN_OLD_SHARE, не для принятия решений о сжатии.

    Кириллица токенизируется плотнее (~2 символа на токен у BPE-словарей
    OpenAI-подобных моделей), латиница/код — ~4 символа на токен.
    """
    chars = 0
    cyr = 0
    for m in messages:
        text = content_to_text(m.get("content"))
        chars += len(text)
        cyr += sum(1 for ch in text if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
        for tc in m.get("tool_calls") or []:
            tc_json = json.dumps(tc, ensure_ascii=False)
            chars += len(tc_json)
            cyr += sum(
                1 for ch in tc_json if "а" <= ch.lower() <= "я" or ch.lower() == "ё"
            )
    latin = chars - cyr
    return max(0, round(cyr / 2 + latin / 4))


def estimate_request_tokens(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
) -> int:
    """Оценка полного текстового payload, включая схемы инструментов."""
    estimate = estimate_tokens(messages)
    if tools:
        estimate += estimate_tokens(
            [{"content": json.dumps(tools, ensure_ascii=False)}]
        )
    return estimate


def model_context_limit(model_id: str) -> int | None:
    """Расчётный безопасный предел входного контекста."""
    from agent_coder.model_catalog import catalog

    m = catalog.get(model_id)
    if m is None:
        return None

    contexts = [
        value
        for value in (
            m.context,
            getattr(m, "endpoint_context_length", 0),
        )
        if value > 0
    ]
    if not contexts:
        return None

    context = min(contexts)
    output_limits = [
        value
        for value in (
            getattr(m, "max_completion_tokens", 0),
            getattr(m, "max_output", 0),
            getattr(m, "max_output_tokens", 0),
        )
        if value > 0
    ]
    reserve = min(output_limits) if output_limits else 4096

    available = max(1, context - reserve)
    prompt_limit = getattr(m, "max_prompt_tokens", 0)
    if prompt_limit > 0:
        available = min(available, prompt_limit)

    return max(1, available * 9 // 10)


def tier_safe_limit(threshold: int | None) -> int | None:
    """Безопасный порог до перехода в дорогой ценовой тир."""
    if threshold is None or threshold <= 0:
        return None
    reserve = max(4096, (threshold + 19) // 20)
    return max(1, threshold - reserve)


def model_soft_limit(model_id: str) -> int:
    """Единый порог истории с учётом ценового тира."""
    from agent_coder.model_catalog import catalog

    m = catalog.get(model_id)
    configured = config.MODEL_HISTORY_TOKEN_LIMITS.get(model_id)

    threshold = getattr(m, "tier_threshold", None)
    if threshold is None:
        from agent_coder.models.data import _FALLBACK_CATALOG

        fallback = _FALLBACK_CATALOG.get(model_id)
        if fallback is not None:
            threshold = fallback.tier_threshold

    physical = model_context_limit(model_id)
    safe = tier_safe_limit(threshold)

    if threshold is None:
        safe = config.MAX_HISTORY_TOKENS

    limits = [value for value in (physical, safe, configured) if value is not None]
    return min(limits) if limits else config.MAX_HISTORY_TOKENS


def soft_limit(session) -> int:
    return model_soft_limit(session.model)


def would_exceed_soft_limit(
    session, text: str, *, tools: list[dict[str, Any]] | None = None
) -> bool:
    """Оценить компактную историю + новый текст до запуска запроса."""
    from agent_coder.agent.history_projection import project_history

    messages = [*session.messages, {"role": "user", "content": text}]
    projected = project_history(
        messages,
        tool_result_meta=getattr(session, "tool_result_meta", None),
    )
    estimate = estimate_request_tokens(projected, tools or [])
    return effective_context_tokens(session, estimate) > soft_limit(session)


# Границы калибровки эвристической оценки по usage провайдера.
RATIO_FLOOR = 0.5
RATIO_CEIL = 2.0


def provider_ratio(session) -> float:
    """Коэффициент эвристики → шкала провайдера: last_input / last_estimate.

    Единые границы RATIO_FLOOR/CEIL. Без факта — 1.0.
    """
    li = getattr(session, "last_input_tokens", 0) or 0
    le = getattr(session, "last_estimate_tokens", 0) or 0
    if li <= 0 or le <= 0:
        return 1.0
    return min(max(li / le, RATIO_FLOOR), RATIO_CEIL)


def effective_context_tokens(session, estimate: int) -> int:
    """Консервативная оценка проекции по последнему измерению."""
    ratio = provider_ratio(session)
    effective = round(estimate * ratio)
    actual = getattr(session, "last_input_tokens", 0) or 0
    previous = getattr(session, "last_estimate_tokens", 0) or 0
    if actual > 0:
        if previous > 0:
            anchored = actual + round((estimate - previous) * ratio)
            effective = max(effective, anchored)
        else:
            effective = max(effective, actual)
    return max(0, effective)


def find_cut(
    messages: list[dict[str, Any]], min_recent: int = MIN_RECENT
) -> int | None:
    """Найти индекс начала «recent»-блока.

    Безопасная точка разреза — сообщение с role 'user' или 'assistant'
    (не 'tool', т.к. tool ссылается на предыдущий assistant.tool_calls).
    Возвращает None, если безопасной точки нет.
    """
    total = len(messages)
    if total < MIN_TOTAL:
        return None
    for i in range(total - min_recent, 0, -1):
        role = messages[i].get("role")
        if role in ("user", "assistant"):
            return i
    return None


def _is_summary(msg: dict[str, Any]) -> bool:
    """Резюме предыдущего сжатия (создаётся в compress())."""
    content = msg.get("content")
    return (
        msg.get("role") in {"user", "assistant"}
        and isinstance(content, str)
        and content.startswith("[Резюме предыдущего контекста")
    )


# Лимиты tool-результатов при сборке транскрипта для резюме.
# read_file режется мягче остальных: fallback head(40%)/tail(40%) от 2048
# оставлял ~800+800 симв. из слайса на 2000 строк — терялись сигнатуры,
# имена функций и номера строк, и модель перечитывала файл заново.
# Это тот же класс бага, что cline#13923 (двойная обрезка: сначала tool,
# потом транспорт).
_SUMMARY_TOOL_LIMITS: dict[str, int] = {"read_file": 8192}
_SUMMARY_DEFAULT_LIMIT = 2048


def _summary_limit(tool_name: str) -> int:
    """Лимит tool-результата в транскрипте для резюме (per-tool)."""
    return _SUMMARY_TOOL_LIMITS.get(tool_name, _SUMMARY_DEFAULT_LIMIT)


def format_for_summary(messages: list[dict[str, Any]]) -> str:
    """Плоский транскрипт для суммаризации.

    Tool-результаты прогоняются через tool_extract (per-tool, 2048) — то же
    сжатие, что и в session.messages, но с меньшим лимитом (резюме нужны
    факты, не полный вывод). Предыдущие резюме пропускаются — они
    передаются отдельно (см. compress).
    """
    tool_names: dict[str, str] = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            tc_id = tc.get("id")
            fn = tc.get("function") or {}
            if tc_id and fn.get("name"):
                tool_names[tc_id] = fn["name"]
    parts: list[str] = []
    for m in messages:
        if _is_summary(m):
            continue
        role = m.get("role")
        content = content_to_text(m.get("content")).strip()
        if role == "user":
            parts.append(f"ПОЛЬЗОВАТЕЛЬ:\n{content[:3000]}")
        elif role == "assistant":
            tcs = m.get("tool_calls") or []
            text = content[:2000]
            if tcs:
                names = ", ".join(
                    (tc.get("function") or {}).get("name", "?") for tc in tcs
                )
                parts.append(f"АССИСТЕНТ: {text}\n[вызвал: {names}]")
            elif text:
                parts.append(f"АССИСТЕНТ:\n{text}")
        elif role == "tool":
            tc_id = m.get("tool_call_id")
            name = tool_names.get(tc_id, "") if isinstance(tc_id, str) else ""
            label = f"[TOOL {name}]" if name else "[TOOL]"
            extracted = tool_extract.extract(
                name or "", {}, content, _summary_limit(name), for_summary=True
            )
            parts.append(f"{label}: {extracted}")
    return "\n\n".join(parts)


_SUMMARY_SYSTEM = """Ты — суммаризатор истории диалога агента-программиста. Сожми старые
сообщения в структурированное резюме.

ЖЁСТКИЕ ПРАВИЛА:
- Используй ТОЛЬКО факты из транскрипта ниже.
- Если чего-то нет в транскрипте — пиши "не было" или пропускай.
- НЕ додумывай имена файлов, SHA коммитов, пути, версии, результаты
  тестов. Копируй их буквально из транскрипта.
- Если факт не подтверждён транскриптом — не включай его.
- Не описывай код, которого нет в транскрипте.
- Не выдумывай номера строк, имена функций, названия коммитов.
- Если ниже передан блок [ИЗВЕСТНЫЕ ФАКТЫ (work_state)] — считай его
  подтверждённым. Используй его для секций "Сделано" и "Осталось",
  НЕ противоречь ему. Narrative пиши только из транскрипта.

ФОРМАТ (строго):
### Задача
<1-3 пункта: что просил пользователь>

### Сделано
<маркированный список: что агент сделал; пути файлов — из транскрипта>

### Проверено
<маркированный список: тесты, проверки; если не проверялось — "не проверялось">

### Осталось
<маркированный список: что не сделано; если всё сделано — "всё сделано">

Русский язык. 10-20 пунктов максимум. Без воды.
"""

_SUMMARY_UPDATE_SYSTEM = """Ты — суммаризатор истории диалога агента-программиста. Тебе дано
ПРЕДЫДУЩЕЕ РЕЗЮМЕ и новые события диалога, произошедшие ПОСЛЕ него.

ЖЁСТКИЕ ПРАВИЛА:
- Используй ТОЛЬКО факты из предыдущего резюме и нового транскрипта.
- НЕ додумывай имена файлов, SHA коммитов, пути, версии, результаты
  тестов. Копируй их буквально.
- Предыдущее резюме могло содержать неточности. Если факт из него
  НЕ подтверждён новым транскриптом — пометь "(не подтверждено)"
  или убери.
- Не копируй галлюцинации из предыдущего резюме.
- Если чего-то нет — пиши "не было" или пропускай.
- Если ниже передан блок [ИЗВЕСТНЫЕ ФАКТЫ (work_state)] — считай его
  подтверждённым. Используй его для секций "Сделано" и "Осталось",
  НЕ противоречь ему. Narrative пиши только из транскрипта.

ФОРМАТ (строго):
### Задача
<1-3 пункта>

### Сделано
<маркированный список; пути — из транскрипта>

### Проверено
<маркированный список; если не проверялось — "не проверялось">

### Осталось
<маркированный список; если всё сделано — "всё сделано">

Русский язык. 10-20 пунктов максимум. Без воды.
"""


_UNCONFIRMED_MARKER = "(не подтверждено)"

# SHA-подобные токены: 7-40 hex-символов, обязательно есть a-f/A-F
# (чтобы не ловить "1048576" — все цифры). \b с обеих сторон, чтобы не
# цеплять hex-куски внутри имён (_abc1234, superdeadbeef).
_SUMMARY_SHA_RE = re.compile(
    r"\b(?=[0-9a-fA-F]{7,40}\b)[0-9a-fA-F]*[a-fA-F][0-9a-fA-F]*\b"
)

# Пути: либо путь с одним и более слэшем (agent_coder/models.py,
# ./scripts/run.sh, /home/user/x.py), либо имя файла с известным
# расширением (pyproject.toml, README.md). Lookbehind/lookahead по
# «словоподобным» символам, чтобы не матчить хвосты строк.
_SUMMARY_PATH_RE = re.compile(
    r"(?<![\w.@+/-])"
    r"(?:"
    r"(?:\.{0,2}/|/)?(?:[A-Za-z0-9._@+-]+/)+[A-Za-z0-9._@+-]+"
    r"|"
    r"[A-Za-z0-9._@+-]+\.(?:py|md|toml|yml|yaml|sh|json|cfg|ini|rs|go"
    r"|js|ts|jsx|tsx|java|rb|php|cpp|hpp|cs|swift|kt|sql|html|css|scss"
    r"|xml|txt|lock|mk)"
    r")"
    r"(?![\w@+/-])"
)

# Чисто цифры/слэши/точки — это не пути, а даты (2024/10/18) и версии.
_PURE_DIGITS_PATH_RE = re.compile(r"^[\d/.\-]+$")


def _validate_summary(summary: str, transcript: str, extra_known: str = "") -> str:
    """Пометить (не подтверждено) выдуманные SHA и пути в резюме.

    Защита независимо от качества модели: SHA-коммиты и пути файлов
    копируются из транскрипта дословно, поэтому любой такой токен,
    которого нет в транскрипте, почти наверняка галлюцинация.

    Поведение:
      - токен, который есть в transcript как подстрока, не трогается;
      - токен, которого нет, получает суффикс (не подтверждено);
      - токен, уже помеченный (не подтверждено), не помечается повторно
        (идемпотентность — важно для повторных сжатий).

    Не удаляет: структура ### Задача/Сделано/Проверено/Осталось
    сохраняется, читатель видит, какие факты требуют перепроверки.

    В update-режиме transcript — только НОВЫЕ события (prev_summary
    передаётся модели отдельно и не входит в transcript). Это
    осознанная строгость: _SUMMARY_UPDATE_SYSTEM сам требует помечать
    факты из предыдущего резюме, не подтверждённые новым транскриптом;
    валидатор ловит то, что модель пропустила.

    extra_known — дополнительный эталон «известных фактов» (work_state
    и/или prev_summary). Токены, встречающиеся в extra_known, не
    помечаются: это не галлюцинация, а факт из structured memory.
    Без этого work_state-факты, которых нет в текущем transcript,
    получали бы ложное (не подтверждено).
    """
    if not summary or not transcript:
        return summary

    def _already_marked(text: str, end: int) -> bool:
        tail = text[end : end + 40].lstrip()
        return tail.startswith(_UNCONFIRMED_MARKER)

    def _is_path_noise(token: str) -> bool:
        return "/" in token and _PURE_DIGITS_PATH_RE.match(token) is not None

    known = transcript + ("\n" + extra_known if extra_known else "")

    def _repl(m: re.Match[str]) -> str:
        token = m.group(0)
        if token in known:
            return token
        if _is_path_noise(token):
            return token
        if _already_marked(m.string, m.end()):
            return token
        return f"{token} {_UNCONFIRMED_MARKER}"

    combined = re.compile(
        rf"(?:{_SUMMARY_PATH_RE.pattern})|(?:{_SUMMARY_SHA_RE.pattern})"
    )
    return combined.sub(_repl, summary)


def _cooldown_active(session_id: str) -> bool:
    until = _fail_until.get(session_id, 0.0)
    return time.monotonic() < until


def _register_failure(session_id: str) -> None:
    n = _fail_streak.get(session_id, 0) + 1
    _fail_streak[session_id] = n
    if n >= _MAX_FAIL_STREAK:
        _fail_until[session_id] = time.monotonic() + _COOLDOWN_SECONDS
        logger.warning(
            "compress: %d неудач подряд — cooldown %.0f с",
            n,
            _COOLDOWN_SECONDS,
        )


def _register_success(session_id: str) -> None:
    _fail_streak.pop(session_id, None)
    _fail_until.pop(session_id, None)


def _summary_model_for(target_model: str) -> str | None:
    """Суммаризация разрешена только явно настроенным моделям."""
    from agent_coder.llm.providers import executor_for

    if executor_for(target_model) != "agent":
        return None
    return _models.SUMMARY_MODELS.get(target_model)


async def compress(
    session, client, *, tools: list[dict[str, Any]] | None = None
) -> CompressionResult | None:
    """Сжать историю сессии.

    Возвращает CompressionResult при успехе (для лога в UI) или None,
    если сжатие не выполнялось/не удалось.
    """
    if _summary_model_for(session.model) is None:
        return None
    if _cooldown_active(session.id):
        return None

    messages = session.messages
    cut = find_cut(messages)
    if cut is None or cut <= 1:
        return None

    old = messages[1:cut]
    recent = messages[cut:]
    if not messages or messages[0].get("role") != "system":
        logger.warning("compress: messages[0] не system — пропускаю")
        return None
    system_msg = messages[0]

    # Защита от «огромного recent-блока»: если сжимаемая часть — малая
    # доля истории, сжатие почти не сэкономит и запустит цикл
    # «резюме от резюме». Лучше подождать, пока старая часть подрастёт.
    from agent_coder.agent.history_projection import project_history

    projected_before = project_history(
        messages,
        tool_result_meta=getattr(session, "tool_result_meta", None),
    )
    ratio = provider_ratio(session)
    old_estimate = estimate_tokens(projected_before[1:cut])
    total_estimate = estimate_request_tokens(projected_before, tools or [])
    share = old_estimate / total_estimate if total_estimate else 1.0

    old_tokens = round(old_estimate * ratio)
    total_tokens = effective_context_tokens(session, total_estimate)
    soft = soft_limit(session)
    emergency = (
        total_tokens > soft * EMERGENCY_SOFT_FACTOR
        and old_tokens >= EMERGENCY_MIN_OLD_TOKENS
    )
    if share < MIN_OLD_SHARE and not emergency:
        logger.info(
            "compress: старая часть ~%d из ~%d токенов (<%.0f%%) — пропускаю",
            old_tokens,
            total_tokens,
            MIN_OLD_SHARE * 100,
        )
        return None
    if share < MIN_OLD_SHARE and emergency:
        logger.warning(
            "compress: аварийный режим — total ~%d > soft*%.1f (%d), "
            "old ~%d (%.0f%%) ниже %.0f%%, но >= %d — сжимаю принудительно",
            total_tokens,
            EMERGENCY_SOFT_FACTOR,
            int(soft * EMERGENCY_SOFT_FACTOR),
            old_tokens,
            share * 100,
            MIN_OLD_SHARE * 100,
            EMERGENCY_MIN_OLD_TOKENS,
        )

    # Предыдущее резюме передаём отдельно, чтобы модель обновила его,
    # а не пересуммаризировала наравне с живым диалогом.
    prev_summary: str | None = None
    for m in old:
        if _is_summary(m):
            prev_summary = content_to_text(m.get("content")).strip()
            break

    # work_state — детерминированные факты, которые LLM не должна
    # потерять/пересуммаризировать.
    from agent_coder.agent.work_state import render_for_prompt

    ws_block = render_for_prompt(getattr(session, "work_state", None))

    def _build_user_content(old_msgs: list[dict[str, Any]]) -> tuple[str, str, str]:
        """(system, user_content, transcript) из old_msgs."""
        tr = format_for_summary(old_msgs)
        if prev_summary:
            uc = f"ПРЕДЫДУЩЕЕ РЕЗЮМЕ:\n{prev_summary}\n\nНОВЫЕ СОБЫТИЯ ДИАЛОГА:\n{tr}"
            sys_msg = _SUMMARY_UPDATE_SYSTEM
        else:
            uc = tr
            sys_msg = _SUMMARY_SYSTEM
        if ws_block:
            uc += f"\n\n[ИЗВЕСТНЫЕ ФАКТЫ (work_state)]:\n{ws_block}"
        return sys_msg, uc, tr

    # Архив — ПОЛНЫЙ old (до возможного retry-дропа). Даже если LLM-сжатие
    # пришлось урезать, оригинал должен попасть в history_archive —
    # иначе search_history не найдёт выброшенное.
    archive_old = old

    system, user_content, transcript = _build_user_content(old)
    if not transcript.strip() and not prev_summary:
        return None

    ptl_retries = _PTL_MAX_RETRIES
    while True:
        try:
            summary_model = _summary_model_for(session.model)
            if summary_model is None:
                return None
            summary_estimate = estimate_tokens(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_content},
                ]
            )
            summary_limit = model_soft_limit(summary_model)
            physical_limit = model_context_limit(summary_model)
            if physical_limit is not None:
                summary_limit = min(summary_limit, physical_limit)

            if summary_estimate > summary_limit:
                logger.warning(
                    "compress: вход суммаризатора ~%d > %d — "
                    "запрос отменён, история сохранена",
                    summary_estimate,
                    summary_limit,
                )
                return None

            resp = await client.chat(
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_content},
                ],
                model=summary_model,
                reasoning_effort="none",
                temperature=0.0,
                session_id=session.id,
                summary_count=session.summary_count + 1,
                source="compress",
                trigger="context_compression",
                task_id=str((getattr(session, "task_state", None) or {}).get("id", "")),
            )
            break
        except Exception as e:
            if not _is_context_length_error(e):
                logger.warning("compress: LLM вызов не удался: %s", e)
                _register_failure(session.id)
                return None
            dropped = _drop_oldest_api_round(old)
            if dropped is None:
                logger.warning(
                    "compress: context-length, дропать нечего (old=%d) — сдаюсь",
                    len(old),
                )
                _register_failure(session.id)
                return None
            old = dropped
            system, user_content, transcript = _build_user_content(old)
            if not transcript.strip() and not prev_summary:
                logger.warning("compress: context-length, transcript пуст — сдаюсь")
                _register_failure(session.id)
                return None
            ptl_retries -= 1
            if ptl_retries <= 0:
                logger.warning("compress: context-length retry исчерпан — сдаюсь")
                _register_failure(session.id)
                return None
            logger.warning(
                "compress: context-length, дропнул старейшие раунды, retry (%d left)",
                ptl_retries,
            )

    text = (getattr(resp.message, "content", None) or "").strip()
    # B11.x: cost summary-вызова — инлайн (author intent: не инкрементим
    # request_count). Учитываем ДО early-return ниже — деньги потрачены
    # и на пустой ответ.
    session.total_usage = session.total_usage + resp.usage
    if getattr(resp, "finish_reason", "") == "length":
        logger.warning("compress: finish_reason=length — история сохранена")
        _register_failure(session.id)
        return None
    if not text:
        logger.warning("compress: пустой ответ модели — пропускаю")
        _register_failure(session.id)
        return None
    # extra_known: факты из prev_summary и work_state легитимны, даже если
    # их нет в текущем transcript (структурная память переживает сжатие).
    text = _validate_summary(
        text, transcript, extra_known=(prev_summary or "") + "\n" + ws_block
    )
    _register_success(session.id)

    # Детерминированный suffix: work_state не LLM-генерирован, поэтому
    # не проходит валидатор и не может быть «галлюцинацией». Гарантия,
    # что факты из state попадут в резюме, даже если суммаризатор их
    # проигнорировал.
    if ws_block:
        text = text + "\n\n" + ws_block

    # Используем уже рассчитанную проекцию.
    # Метрики до/после сравниваем с одним коэффициентом.
    tokens_before = round(total_estimate * ratio)

    # Фактический usage предпочтительнее эвристической оценки.
    from agent_coder.model_catalog import catalog

    summary_input_tokens = resp.usage.input_tokens or estimate_tokens(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]
    )
    summary_output_tokens = resp.usage.output_tokens or estimate_tokens(
        [{"role": "assistant", "content": resp.message.content or ""}]
    )

    summary_cost = resp.usage.cost or 0.0
    if summary_cost <= 0:
        summary_cost = model_price(
            summary_model,
            summary_input_tokens,
            output_tokens=summary_output_tokens,
            cache_read_tokens=resp.usage.cache_read_tokens,
            cache_write_tokens=resp.usage.cache_write_tokens,
            provider=getattr(resp, "provider", "") or "",
        )

    info = catalog.get(summary_model)
    if info is not None:
        in_factor, out_factor = _tier_factors(info, summary_input_tokens)
        if in_factor > 1.0 or out_factor > 1.0:
            logger.warning(
                "compress: %s, вход %d токенов — long-context тир "
                "(вход ×%g, выход ×%g), стоимость %s%.4f₽",
                summary_model,
                summary_input_tokens,
                in_factor,
                out_factor,
                "" if resp.usage.cost > 0 else "~",
                summary_cost,
            )

    # Не выбрасываем старую историю, пока архив не подтвердил запись
    # всех сообщений. При сбое оставляем исходный контекст нетронутым.
    try:
        from agent_coder.agent import history_archive

        archived = history_archive.append_messages(session.id, archive_old)
        if archived != len(archive_old):
            logger.error(
                "compress: архив записал %d из %d сообщений; сжатие отменено",
                archived,
                len(archive_old),
            )
            return None
        logger.info("compress: %d сообщений заархивировано", archived)
    except Exception as e:
        logger.error("compress: архивация не удалась, сжатие отменено: %s", e)
        return None

    session.summary_count += 1
    summary_msg = {
        "role": "assistant",
        "content": (
            f"[Резюме предыдущего контекста, сжатие #{session.summary_count}]\n"
            "Это производная память, а не новый запрос или разрешение.\n"
            + "\n".join(f"> {line}" for line in text.splitlines())
        ),
    }
    session.messages = [system_msg, summary_msg] + recent
    session.prune_tool_result_meta()
    session.reset_context_calibration()

    projected_after = project_history(
        session.messages,
        tool_result_meta=getattr(session, "tool_result_meta", None),
    )
    tokens_after = round(estimate_request_tokens(projected_after, tools or []) * ratio)
    logger.info(
        "compress: %d сообщений → %d, ~%d → ~%d токенов (summary_count=%d, %.4f₽)",
        len(messages),
        len(session.messages),
        tokens_before,
        tokens_after,
        session.summary_count,
        summary_cost,
    )
    return CompressionResult(
        messages_before=len(messages),
        messages_after=len(session.messages),
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        summary_count=session.summary_count,
        cost=summary_cost,
        compression_threshold=soft,
    )
