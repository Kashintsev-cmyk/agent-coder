"""Long-context тир RouterAI (variable_pricings, type=prompt-threshold).

Пример формы данных — llms-full.md:813-819: у endpoint есть порог по токенам
промпта и цена после порога; коэффициент тира = цена после порога / базовая цена.
"""

from __future__ import annotations

import pytest

from agent_coder.model_catalog import ModelCatalog


def _ep(
    prompt: float,
    completion: float,
    variable_pricings: list[dict] | None = None,
) -> dict:
    return {
        "provider_name": "P",
        "pricing": {"prompt": prompt, "completion": completion},
        "variable_pricings": variable_pricings or [],
    }


def test_no_tier_returns_zero_threshold():
    eps = [_ep(1e-05, 2e-05, [])]
    assert ModelCatalog._extract_tier(eps) == (0, 1.0, 1.0)


def test_prompt_threshold_gives_input_factor():
    eps = [
        _ep(
            1e-05,
            2e-05,
            [{"type": "prompt-threshold", "prompt": 2e-05, "threshold": 200_000}],
        )
    ]
    threshold, in_f, out_f = ModelCatalog._extract_tier(eps)
    assert threshold == 200_000
    assert in_f == pytest.approx(2.0)
    assert out_f == 1.0


def test_completion_factor_when_completion_tier_present():
    eps = [
        _ep(
            1e-05,
            2e-05,
            [
                {
                    "type": "prompt-threshold",
                    "prompt": 1e-05,
                    "completion": 3e-05,
                    "threshold": 100_000,
                }
            ],
        )
    ]
    threshold, in_f, out_f = ModelCatalog._extract_tier(eps)
    assert threshold == 100_000
    assert in_f == pytest.approx(1.0)
    assert out_f == pytest.approx(1.5)


def test_minimal_threshold_wins_across_providers():
    eps = [
        _ep(
            1e-05,
            2e-05,
            [{"type": "prompt-threshold", "prompt": 2e-05, "threshold": 272_000}],
        ),
        _ep(
            1e-05,
            2e-05,
            [{"type": "prompt-threshold", "prompt": 5e-05, "threshold": 100_000}],
        ),
    ]
    threshold, in_f, _ = ModelCatalog._extract_tier(eps)
    assert threshold == 100_000
    assert in_f == pytest.approx(5.0)


def test_time_of_day_and_bad_threshold_are_ignored():
    eps = [
        _ep(
            1e-05,
            2e-05,
            [
                {"type": "time-of-day", "prompt": 5e-05, "utc_start": 0, "utc_end": 1},
                {"type": "prompt-threshold", "prompt": 5e-05, "threshold": 0},
                {"type": "prompt-threshold", "prompt": 5e-05, "threshold": "x"},
            ],
        )
    ]
    assert ModelCatalog._extract_tier(eps) == (0, 1.0, 1.0)
