"""Тесты capability-флагов ModelInfo, каталога и хелперов supports/capabilities."""

from __future__ import annotations

import pytest

from agent_coder.config import config
from agent_coder.model_catalog import catalog
from agent_coder.models import (
    CAPABILITIES,
    DEFAULT_REASONING,
    REASONING_LEVELS,
    ModelInfo,
    _make_placeholder,
    capabilities,
    feature_badges,
    find_model,
    reasoning_levels_for,
    supports,
)

# --- ModelInfo: дефолты и инварианты ---


def test_modelinfo_defaults():
    m = ModelInfo(
        id="x",
        name="x",
        context=1,
        reasoning=False,
        input_price=0,
        output_price=0,
        tag="x",
    )
    assert m.vision is False
    assert m.tools is True
    assert m.reasoning_effort is False
    assert m.web_search_builtin is False


def test_reasoning_effort_requires_reasoning():
    with pytest.raises(ValueError):
        ModelInfo(
            id="x",
            name="x",
            context=1,
            reasoning=False,
            reasoning_effort=True,
        )


# --- Каталог и сборка списка моделей из config ---


def test_catalog_all_matches_config_ids():
    assert [m.id for m in catalog.all()] == config.CURATED_MODEL_IDS


def test_curated_ids_are_unique():
    ids = config.CURATED_MODEL_IDS
    assert len(ids) == len(set(ids))


def test_default_model_in_curated():
    default = catalog.default()
    assert default is not None
    assert default.id == config.DEFAULT_MODEL_ID


def test_placeholder_for_unknown_id():
    m = _make_placeholder("no/such-model-xyz")
    assert m.name == "no/such-model-xyz"
    assert m.context == 0
    assert m.tag == "unknown"
    assert m.vision is False
    assert m.reasoning is False
    assert m.reasoning_effort is False
    assert m.web_search_builtin is False
    assert m.tools is True
    assert m.input_price == 0.0
    assert m.output_price == 0.0


# --- supports / capabilities ---


def test_supports_known_reasoning():
    reasoning_model = next(m for m in catalog.all() if m.reasoning)
    assert supports(reasoning_model.id, "reasoning") is True


def test_supports_unknown_model_defaults():
    unknown = "no/such-model-xyz"
    for cap in CAPABILITIES:
        assert supports(unknown, cap) is False


def test_supports_bad_cap():
    with pytest.raises(ValueError):
        supports("any", "bogus")


def test_capabilities_sorted():
    for model_id in [m.id for m in catalog.all()] + ["no/such-model-xyz"]:
        caps = capabilities(model_id)
        assert caps == sorted(caps)
        assert set(caps) <= set(CAPABILITIES)


def test_capabilities_unknown_model():
    assert capabilities("no/such-model-xyz") == []


def test_capabilities_web_search_builtin():
    # Модели с встроенным web search, помеченные в каталоге.
    searched = [m.id for m in catalog.all() if m.web_search_builtin]
    for mid in searched:
        assert supports(mid, "web_search_builtin") is True
        assert "web_search_builtin" in capabilities(mid)


# --- find_model ---


def test_find_model_known():
    first = catalog.all()[0]
    assert find_model(first.id) == first


def test_find_model_unknown():
    assert find_model("no/such-model-xyz") is None


def test_supports_delegates_to_catalog(monkeypatch):
    """supports() читает флаги из catalog._models, а не из static-списка."""
    fake = ModelInfo(
        id="test/x",
        name="Test X",
        context=1000,
        reasoning=True,
        vision=True,
        tools=True,
    )
    monkeypatch.setattr(catalog, "_models", {"test/x": fake})
    assert supports("test/x", "vision") is True
    assert supports("test/x", "tools") is True
    assert supports("test/x", "web_search_builtin") is False
    assert capabilities("test/x") == sorted(["vision", "tools", "reasoning"])


# --- Reasoning UI levels ---


def test_reasoning_levels_only_include_none_for_probed_models():
    # "none" реально выключает reasoning — проверено пробой (18 → 0 токенов).
    assert "none" in reasoning_levels_for("deepseek/deepseek-v4.1-flash-1017", True)
    assert reasoning_levels_for("openai/gpt-6-luna", False) == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]
    # Модель без подтверждённой поддержки effort и без пробы — уровень не предлагаем.
    assert reasoning_levels_for("z-ai/glm-5.3-flash", False) == []
    assert reasoning_levels_for("unknown/model", False) == []


def test_none_hidden_for_models_that_reject_it():
    # Haiku 5.5 отвечает 400 на "none": supported values — low..max.
    levels = reasoning_levels_for("anthropic/claude-haiku-5.5", True)
    assert "none" not in levels
    assert levels  # остальные уровни остаются доступны пользователю


def test_claude_55_reasoning_levels_ignore_incomplete_catalog_capability():
    expected = ["low", "medium", "high", "xhigh", "max"]
    for model_id in (
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
    ):
        assert reasoning_levels_for(model_id, False) == expected


def test_claude_55_verbosity_levels_ignore_incomplete_catalog_capability():
    from agent_coder.models import verbosity_levels_for

    expected = ["low", "medium", "high", "xhigh", "max"]
    for model_id in (
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
    ):
        assert verbosity_levels_for(model_id, False) == expected


def test_minimal_not_offered_anywhere():
    # "minimal" даёт 400 у gpt-6-luna (GPT-5.1-семейство) — не предлагаем.
    assert "minimal" not in REASONING_LEVELS
    for model_id in ("deepseek/deepseek-v4.1-flash-1017", "openai/gpt-6-luna"):
        assert "minimal" not in reasoning_levels_for(model_id, True)


def test_default_reasoning_is_disabled():
    # Политика: все настройки выключены по умолчанию, выбор — за пользователем.
    assert DEFAULT_REASONING == "none"


# --- feature_badges ---


def test_feature_badges_none():
    assert feature_badges(None) == ""


def test_feature_badges_full():
    m = ModelInfo(
        id="test/full",
        name="Full",
        context=1000,
        reasoning=True,
        vision=True,
        tools=True,
        reasoning_effort=True,
        web_search_builtin=True,
    )
    assert feature_badges(m) == "👁🌐⚙🔧"


def test_feature_badges_minimal():
    m = ModelInfo(
        id="test/min",
        name="Min",
        context=1000,
        reasoning=False,
        vision=False,
        tools=True,
        web_search_builtin=False,
    )
    assert feature_badges(m) == "🔧"


def test_feature_badges_reasoning_only():
    m = ModelInfo(
        id="test/r",
        name="R",
        context=1000,
        reasoning=True,
        vision=False,
        tools=False,
        reasoning_effort=False,
        web_search_builtin=False,
    )
    assert feature_badges(m) == "🧠"


def test_feature_badges_order():
    m = ModelInfo(
        id="test/ord",
        name="Ord",
        context=1000,
        reasoning=True,
        vision=True,
        tools=True,
        reasoning_effort=True,
        web_search_builtin=True,
    )
    b = feature_badges(m)
    assert b.index("👁") < b.index("🌐")
    assert b.index("🌐") < b.index("⚙")
    assert b.index("⚙") < b.index("🔧")


def test_recommended_reasoning_defaults_for_seven_models():
    from agent_coder.models import default_reasoning_for

    expected = {
        "anthropic/claude-fable-5.2": "high",
        "anthropic/claude-opus-5.5": "medium",
        "anthropic/claude-sonnet-5.5": "high",
        "anthropic/claude-haiku-5.5": "medium",
        "openai/gpt-6.2-sol": "medium",
        "openai/gpt-6-luna": "medium",
        "deepseek/deepseek-v4.1-flash-1017": "high",
    }
    assert {model: default_reasoning_for(model) for model in expected} == expected


def test_recommended_verbosity_defaults_for_openai_gpt6():
    from agent_coder.models import default_verbosity_for

    assert default_verbosity_for("openai/gpt-6.2-sol") == "medium"
    assert default_verbosity_for("openai/gpt-6-luna") == "medium"
    for model in (
        "anthropic/claude-fable-5.2",
        "anthropic/claude-opus-5.5",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-haiku-5.5",
        "deepseek/deepseek-v4.1-flash-1017",
    ):
        assert default_verbosity_for(model) == ""


def test_reasoning_levels_claude_no_none():
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for("anthropic/claude-opus-5.5", True)
    assert "none" not in levels
    assert "xhigh" in levels and "max" in levels


def test_reasoning_levels_gpt6_has_none_no_minimal():
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for("openai/gpt-6-luna", True)
    assert "none" in levels
    assert "minimal" not in levels


def test_reasoning_levels_sol_no_none():
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for("openai/gpt-6.2-sol", True)
    assert "none" not in levels
    assert "low" in levels


def test_effective_service_tier_uses_safe_default_for_gpt62_sol():
    from agent_coder.models import effective_service_tier

    assert (
        effective_service_tier("openai/gpt-6.2-sol", configured_tier="flex")
        == "default"
    )
    assert (
        effective_service_tier(
            "openai/gpt-6.2-sol", session_tier="flex", configured_tier="priority"
        )
        == "default"
    )
    assert (
        effective_service_tier("openai/gpt-6-luna", configured_tier="flex") == "default"
    )
    assert effective_service_tier("openai/gpt-6-luna", session_tier="flex") == "flex"
