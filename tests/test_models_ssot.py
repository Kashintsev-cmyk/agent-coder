"""SSOT моделей: значения из JSON совпадают с прежними дефолтами, ссылки целы."""

from __future__ import annotations

import pytest

from agent_coder import models
from agent_coder.config import config
from agent_coder.models import data as models_data

PREVIOUS_DEFAULT = "openai/gpt-6.2-sol"
PREVIOUS_SUMMARY_DEFAULT = "openai/gpt-6-luna"
PREVIOUS_SUMMARY_PREFIX = {
    "anthropic/": "anthropic/claude-haiku-5.5",
    "deepseek/": "deepseek/deepseek-v4.1-flash-1017",
}
PREVIOUS_HISTORY_LIMITS = {
    "deepseek/deepseek-v4.1-flash-1017": 400000,
    "anthropic/claude-haiku-5.5": 90000,
    "openai/gpt-6-luna": 250000,
    "openai/gpt-6.2-sol": 250000,
    "anthropic/claude-sonnet-5.5": 250000,
    "anthropic/claude-opus-5.5": 250000,
    "anthropic/claude-fable-5.2": 250000,
}


def test_default_model_matches_previous_value() -> None:
    assert models.DEFAULT_MODEL_ID == PREVIOUS_DEFAULT
    assert models.RECOMMENDED_MODEL_BY_MODE == {"plan": PREVIOUS_DEFAULT}


def test_summary_routing_matches_previous_values() -> None:
    assert models.SUMMARY_DEFAULT_MODEL == PREVIOUS_SUMMARY_DEFAULT
    assert models.SUMMARY_BY_PREFIX == PREVIOUS_SUMMARY_PREFIX
    assert models.SUMMARY_TIER_FALLBACK_MODEL == "deepseek/deepseek-v4.1-flash-1017"


def test_history_limits_match_previous_env_default() -> None:
    assert models.MODEL_HISTORY_TOKEN_LIMIT_DEFAULTS == PREVIOUS_HISTORY_LIMITS


def test_mode_fit_covers_all_catalog_models_for_plan() -> None:
    assert set(models.MODEL_MODE_FIT) == set(models._FALLBACK_CATALOG)
    assert all(modes == ["plan"] for modes in models.MODEL_MODE_FIT.values())


def test_config_reads_ssot_values() -> None:
    assert config.DEFAULT_MODEL_ID == models.DEFAULT_MODEL_ID
    assert config.RECOMMENDED_MODEL_BY_MODE == models.RECOMMENDED_MODEL_BY_MODE
    assert config.SUMMARY_MODEL == models.SUMMARY_DEFAULT_MODEL
    assert config.MODEL_MODE_FIT == models.MODEL_MODE_FIT


def test_refs_resolve_in_catalog() -> None:
    catalog = models_data._REG.catalog
    refs = [
        models.DEFAULT_MODEL_ID,
        models.SUMMARY_DEFAULT_MODEL,
        models.SUMMARY_TIER_FALLBACK_MODEL,
        *models.RECOMMENDED_MODEL_BY_MODE.values(),
        *models.SUMMARY_BY_PREFIX.values(),
    ]
    missing = [mid for mid in refs if mid not in catalog]
    assert missing == []


def test_check_refs_rejects_typo() -> None:
    broken = {
        "default_model": "openai/gpt-6.2-solx",
        "recommended_by_mode": {},
        "summary": {"default": "x", "by_prefix": {}, "tier_fallback": "x"},
    }
    reg = models_data._REG
    with pytest.raises(ValueError, match="default_model"):
        models_data._check_refs(broken, reg)
