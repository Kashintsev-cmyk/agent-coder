"""Живой пробник reasoning/verbosity/max_tokens по RouterAI.

Назначение: выяснить экспериментально, какие параметры реально доходят до
провайдера у конкретной модели, а какие молча игнорируются или дают ошибку.
Это единственный способ узнать правду: ``/models`` отдаёт АГРЕГАТ
``supported_parameters`` по всем endpoint'ам и врёт (см. комментарии в
``agent_coder/models.py``).

Проба идёт через БОЕВОЙ путь сборки запроса — ``_build_request_kwargs`` и
``LLMClient`` — чтобы измерялось именно то, что уходит в проде.

Метрика: ``reasoning_tokens`` и ``output_tokens`` из usage ответа. Если
параметр доходит, счётчик reasoning-токенов меняется; если игнорируется —
остаётся на дефолте провайдера.

    .venv/bin/python scripts/reasoning_probe.py
    .venv/bin/python scripts/reasoning_probe.py --models deepseek/deepseek-v4.1-flash-1017

Скрипт делает реальные платные запросы и печатает их количество и стоимость.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

from agent_coder.config import config
from agent_coder.llm.client import (
    LLMClient,
    _build_request_kwargs,
    _extract_usage,
)

# Задача, где reasoning проявляется отчётливо: без рассуждений модель отвечает
# сразу, с ними — генерирует цепочку. Короткий ответ держит стоимость низкой.
PROMPT = "Сколько будет 17 * 23? Ответь одним числом."

DEFAULT_MODELS = [
    "deepseek/deepseek-v4.1-flash-1017",
    "anthropic/claude-haiku-5.5",
    "openai/gpt-6-luna",
]

# Пробы: явное включение всех параметров на максимуме, затем градации.
# max_tokens намеренно мал — нам нужен факт доставки параметра, не длинный ответ.
CASES: list[dict[str, Any]] = [
    {"label": "baseline (ничего не задано)", "kwargs": {}},
    {"label": "effort=none", "kwargs": {"reasoning_effort": "none"}},
    {"label": "effort=minimal", "kwargs": {"reasoning_effort": "minimal"}},
    {"label": "effort=medium", "kwargs": {"reasoning_effort": "medium"}},
    {"label": "effort=high", "kwargs": {"reasoning_effort": "high"}},
    {"label": "verbosity=low", "kwargs": {"verbosity": "low"}},
    {"label": "verbosity=high", "kwargs": {"verbosity": "high"}},
    {"label": "temperature=0.0", "kwargs": {"temperature": 0.0}},
    {"label": "max_tokens=64", "kwargs": {"max_tokens": 64}},
    {
        "label": "всё явно: effort=high+verbosity=high+max_tokens=64",
        "kwargs": {
            "reasoning_effort": "high",
            "verbosity": "high",
            "max_tokens": 64,
        },
    },
]

# Пробы альтернативных ФОРМ передачи reasoning. Официальная документация
# расходится: Anthropic знает только `thinking`, OpenAI — `reasoning.effort`
# внутри Chat Completions, DeepSeek вообще не документирует reasoning_effort.
# RouterAI (OpenRouter-совместимый) рекомендует unified-объект
# `reasoning: {effort, max_tokens, exclude}`. Здесь проверяем, что из этого
# реально принимается и что реально меняет счётчик reasoning-токенов.
#
# `extra` уходит в extra_body как есть — это провайдерский слой.
FORM_CASES: list[dict[str, Any]] = [
    {
        "label": "объект reasoning.effort=none",
        "extra": {"reasoning": {"effort": "none"}},
    },
    {"label": "объект reasoning.effort=low", "extra": {"reasoning": {"effort": "low"}}},
    {
        "label": "объект reasoning.effort=high",
        "extra": {"reasoning": {"effort": "high"}},
    },
    {
        "label": "объект reasoning.max_tokens=1024",
        "extra": {"reasoning": {"max_tokens": 1024}},
    },
    {
        "label": "объект reasoning.exclude=true (effort=high)",
        "extra": {"reasoning": {"effort": "high", "exclude": True}},
    },
    {
        "label": "объект reasoning.exclude=false (effort=high)",
        "extra": {"reasoning": {"effort": "high", "exclude": False}},
    },
    {
        "label": "Claude thinking=disabled",
        "extra": {"thinking": {"type": "disabled"}},
    },
    {
        "label": "Claude thinking=enabled budget=1024",
        "extra": {"thinking": {"type": "enabled", "budget_tokens": 1024}},
    },
    {
        "label": "Claude thinking=enabled budget=4096",
        "extra": {"thinking": {"type": "enabled", "budget_tokens": 4096}},
    },
    {"label": "include_reasoning=true", "extra": {"include_reasoning": True}},
]

MSG = [{"role": "user", "content": PROMPT}]


def _describe(kwargs: dict[str, Any]) -> str:
    """Короткое описание того, что реально уйдёт в запросе."""
    shown: dict[str, Any] = {}
    for key in ("reasoning_effort", "verbosity", "temperature", "max_tokens"):
        if key in kwargs:
            shown[key] = kwargs[key]
    if "extra_body" in kwargs:
        shown["extra_body"] = kwargs["extra_body"]
    return ", ".join(f"{k}={v}" for k, v in shown.items()) or "—"


def _print_result(result: dict[str, Any]) -> None:
    """Единый вывод результата кейса."""
    if "error" in result:
        print(f"  ОШИБКА: {result['error']}")
        return
    print(
        f"  reasoning_tokens={result['reasoning_tokens']} "
        f"output_tokens={result['output_tokens']} "
        f"input_tokens={result['input_tokens']} "
        f"cost={result['cost']:.6f}"
    )
    print(f"  ответ: {result['text']!r}")
    print(
        f"  reasoning: len={result['reasoning_len']} head={result['reasoning_head']!r}"
    )


async def _run_case(
    client: LLMClient, model: str, case: dict[str, Any]
) -> dict[str, Any]:
    kwargs = case.get("kwargs", {})
    # `extra` — сырой провайдерский слой (форма reasoning/thinking), минуя
    # боевую сборку kwargs: цель — проверить саму ФОРМУ, а не наш маппинг.
    extra = case.get("extra")
    try:
        if extra is not None:
            built = _build_request_kwargs(model, MSG, max_tokens=0)
            built.setdefault("extra_body", {}).update(extra)
            response = await client.client.chat.completions.create(**built)
            usage = _extract_usage(response)
            # Пустой ответ (провайдер вернул error вместо choices) — это тоже
            # результат пробы: параметр отвергнут.
            choices = getattr(response, "choices", None)
            if not choices:
                extra_info = getattr(response, "model_extra", None)
                return {"error": f"нет choices; ответ: {extra_info}"}
            choice = choices[0]
            msg = choice.message
            text = (getattr(msg, "content", None) or "").strip().replace("\n", " ")
            reasoning = (
                (getattr(msg, "reasoning", None) or "").strip().replace("\n", " ")
            )
            return {
                "reasoning_tokens": usage.reasoning_tokens,
                "output_tokens": usage.output_tokens,
                "input_tokens": usage.input_tokens,
                "cost": usage.cost,
                "text": text[:40],
                "reasoning_len": len(reasoning),
                "reasoning_head": reasoning[:40],
            }
        response = await client.chat(
            MSG,
            model=model,
            reasoning_effort=kwargs.get("reasoning_effort"),
            verbosity=kwargs.get("verbosity"),
            temperature=kwargs.get("temperature"),
            max_tokens=kwargs.get("max_tokens", 0),
            source="probe",
        )
    except Exception as exc:  # noqa: BLE001 — проба: любая ошибка = результат
        return {"error": f"{type(exc).__name__}: {exc}"}
    usage = response.usage
    text = (response.message.content or "").strip().replace("\n", " ")
    reasoning = (response.message.reasoning or "").strip().replace("\n", " ")
    return {
        "reasoning_tokens": usage.reasoning_tokens,
        "output_tokens": usage.output_tokens,
        "input_tokens": usage.input_tokens,
        "cost": usage.cost,
        "text": text[:40],
        # Наличие непустого reasoning — прямой признак, что модель рассуждала.
        "reasoning_len": len(reasoning),
        "reasoning_head": reasoning[:40],
    }


async def probe(model: str) -> None:
    print(f"\n{'=' * 78}\nМодель: {model}\n{'=' * 78}")
    client = LLMClient()
    await client.start()
    try:
        for case in CASES:
            built = _build_request_kwargs(
                model,
                MSG,
                **{k: v for k, v in case["kwargs"].items() if k != "max_tokens"},
                max_tokens=case["kwargs"].get("max_tokens", 0),
            )
            result = await _run_case(client, model, case)
            print(f"\n[{case['label']}]")
            print(f"  отправлено: {_describe(built)}")
            _print_result(result)

        print(f"\n{'-' * 78}\nФормы reasoning/thinking (сырой extra_body)\n{'-' * 78}")
        for case in FORM_CASES:
            result = await _run_case(client, model, case)
            print(f"\n[{case['label']}]")
            print(f"  extra_body: {case['extra']}")
            _print_result(result)
    finally:
        await client.close()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models",
        nargs="*",
        default=DEFAULT_MODELS,
        help="ID моделей (по умолчанию: DeepSeek flash, Haiku, Luna)",
    )
    args = parser.parse_args()

    if not config.ROUTERAI_API_KEY:
        print("ROUTERAI_API_KEY не установлен", file=sys.stderr)
        return 1

    print(
        f"Моделей: {len(args.models)}, проб на модель: {len(CASES)}, "
        f"всего запросов: {len(args.models) * len(CASES)}"
    )
    for model in args.models:
        await probe(model)
    print("\nГотово.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
