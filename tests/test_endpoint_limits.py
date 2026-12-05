"""Лимиты модели учитывают маршрутизацию endpoint по ``status``.

``status: 0`` — штатный провайдер; ``status < 0`` — временно деприоритизирован
(llms-full.md:840). Понижённые исключаются из минимума лимитов, если есть
штатные endpoint; если понижены все — учитываются все.
"""

from __future__ import annotations

from agent_coder.model_catalog import ModelCatalog
from agent_coder.models import ModelInfo


def _model() -> ModelInfo:
    return ModelInfo(
        id="vendor/model", name="Model", context=1_000_000, reasoning=False
    )


def _merge(endpoints: list[dict]) -> ModelInfo:
    return ModelCatalog()._merge_endpoints(_model(), {"data": {"endpoints": endpoints}})


def test_routable_excludes_deprioritized_when_healthy_exist():
    eps = [{"status": 0, "x": 1}, {"status": -1, "x": 2}]
    assert ModelCatalog._routable_endpoints(eps) == [{"status": 0, "x": 1}]


def test_routable_keeps_all_when_everything_deprioritized():
    eps = [{"status": -1, "x": 1}, {"status": -2, "x": 2}]
    assert ModelCatalog._routable_endpoints(eps) == eps


def test_routable_keeps_endpoints_without_status():
    eps = [{"x": 1}, {"status": -1, "x": 2}]
    assert ModelCatalog._routable_endpoints(eps) == [{"x": 1}]


def test_deprioritized_low_completion_limit_ignored():
    m = _merge(
        [
            {"status": 0, "max_completion_tokens": 64_000},
            {"status": -1, "max_completion_tokens": 8_000},
        ]
    )
    assert m.max_completion_tokens == 64_000


def test_deprioritized_low_prompt_limit_ignored():
    m = _merge(
        [
            {"status": 0, "max_prompt_tokens": 200_000},
            {"status": -1, "max_prompt_tokens": 32_000},
        ]
    )
    assert m.max_prompt_tokens == 200_000


def test_deprioritized_low_context_ignored():
    m = _merge(
        [
            {"status": 0, "context_length": 800_000},
            {"status": -1, "context_length": 128_000},
        ]
    )
    assert m.endpoint_context_length == 800_000


def test_all_deprioritized_limits_still_used():
    m = _merge(
        [
            {"status": -1, "max_completion_tokens": 8_000},
            {"status": -2, "max_completion_tokens": 16_000},
        ]
    )
    assert m.max_completion_tokens == 8_000


def test_zero_limit_on_healthy_endpoint_stays_unknown():
    m = _merge([{"status": 0, "max_completion_tokens": 0}])
    assert m.max_completion_tokens == 0
