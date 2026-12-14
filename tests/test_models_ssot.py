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


def test_default_model_matches_previous_value() -> None:
    assert models.DEFAULT_MODEL_ID == PREVIOUS_DEFAULT
    assert models.RECOMMENDED_MODEL_ID == PREVIOUS_DEFAULT


def test_summary_routing_only_for_tier_models() -> None:
    assert models.SUMMARY_MODELS == {
        "anthropic/claude-haiku-5.5": "anthropic/claude-haiku-5.5",
        "openai/gpt-6-luna": "openai/gpt-6-luna",
        "openai/gpt-6.2-sol": "openai/gpt-6-luna",
    }


def test_no_fixed_history_limits_in_catalog() -> None:
    assert models.MODEL_HISTORY_TOKEN_LIMIT_DEFAULTS == {}


def test_mode_fit_covers_all_catalog_models_for_plan() -> None:
    assert set(models.MODEL_MODE_FIT) == set(models._FALLBACK_CATALOG)
    assert all(bool(modes) for modes in models.MODEL_MODE_FIT.values())


def test_config_reads_ssot_values() -> None:
    assert config.DEFAULT_MODEL_ID == models.DEFAULT_MODEL_ID
    assert config.RECOMMENDED_MODEL_ID == models.RECOMMENDED_MODEL_ID
    assert models.SUMMARY_MODELS["openai/gpt-6-luna"] == config.SUMMARY_MODEL
    assert config.MODEL_MODE_FIT == models.MODEL_MODE_FIT


def test_refs_resolve_in_catalog() -> None:
    catalog = models_data._REG.catalog
    refs = [
        models.DEFAULT_MODEL_ID,
        models.RECOMMENDED_MODEL_ID,
        *models.SUMMARY_MODELS.keys(),
        *models.SUMMARY_MODELS.values(),
    ]
    missing = [mid for mid in refs if mid not in catalog]
    assert missing == []


def test_check_refs_rejects_typo() -> None:
    broken = {
        "default_model": "openai/gpt-6.2-solx",
        "recommended_model": models.DEFAULT_MODEL_ID,
        "summary": {"by_model": {}},
    }
    reg = models_data._REG
    with pytest.raises(ValueError, match="summary.by_model"):
        models_data._check_refs(broken, reg)


def test_check_refs_accepts_cross_model_summary() -> None:
    common = {
        "default_model": "openai/gpt-6.2-sol",
        "recommended_model": models.DEFAULT_MODEL_ID,
        "summary": {
            "by_model": {
                "openai/gpt-6.2-sol": "openai/gpt-6-luna",
            }
        },
    }
    models_data._check_refs(common, models_data._REG)


@pytest.mark.parametrize(
    ("source", "summarizer"),
    [
        ("unknown/model", "openai/gpt-6-luna"),
        ("openai/gpt-6.2-sol", "unknown/model"),
    ],
)
def test_check_refs_rejects_unknown_summary_model(source, summarizer):
    common = {
        "default_model": "openai/gpt-6.2-sol",
        "recommended_model": models.DEFAULT_MODEL_ID,
        "summary": {"by_model": {source: summarizer}},
    }
    with pytest.raises(ValueError, match="нет в каталоге"):
        models_data._check_refs(common, models_data._REG)
