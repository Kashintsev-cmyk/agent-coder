"""Golden-тест поведения реестра моделей (`agent_coder.models`).

Фиксирует результаты публичных функций для всех известных id: метаданные,
профили, reasoning/verbosity/service tier. Нужен, чтобы перенос данных в JSON
не менял поведение.

Фикстура `tests/fixtures/models_golden.json` снята с кода до переноса
(коммит c16d985). Регенерация только при намеренном изменении поведения:
    python tests/test_models_golden.py --regen
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_coder import models as m

FIXTURE = Path(__file__).parent / "fixtures" / "models_golden.json"

SESSION_TIERS = ("", "default", "flex", "priority", "bogus")
CONFIGURED_TIERS = ("default", "flex", "priority")


def _model_snapshot(model_id: str) -> dict[str, Any]:
    info = m._FALLBACK_CATALOG.get(model_id)
    return {
        "catalog": asdict(info) if info is not None else None,
        "feature_badges": m.feature_badges(info),
        "profile": m.get_profile(model_id),
        "default_reasoning": m.default_reasoning_for(model_id),
        "default_verbosity": m.default_verbosity_for(model_id),
        "service_tiers": list(m.service_tiers_for(model_id)),
        "effective_tier": {
            f"{session}|{configured}": m.effective_service_tier(
                model_id, session, configured
            )
            for session in SESSION_TIERS
            for configured in CONFIGURED_TIERS
        },
        "reasoning_levels": {
            str(flag): m.reasoning_levels_for(model_id, flag) for flag in (True, False)
        },
        "verbosity_levels": {
            str(flag): m.verbosity_levels_for(model_id, flag) for flag in (True, False)
        },
    }


def _constants() -> dict[str, Any]:
    return {
        "CAPABILITIES": list(m.CAPABILITIES),
        "REASONING_LEVELS": list(m.REASONING_LEVELS),
        "DEFAULT_REASONING": m.DEFAULT_REASONING,
        "VERBOSITY_LEVELS": list(m.VERBOSITY_LEVELS),
        "VERBOSITY_SETTINGS_LEVELS": list(m.VERBOSITY_SETTINGS_LEVELS),
        "DEFAULT_VERBOSITY": m.DEFAULT_VERBOSITY,
        "CURATED_ORDER": list(m.CURATED_ORDER),
        "LEGACY_IDS": sorted(m.LEGACY_IDS),
        "MODEL_PROFILE_IDS": sorted(m.MODEL_PROFILES),
    }


def build_snapshot(ids: list[str]) -> dict[str, Any]:
    """Полный снимок поведения для списка id (порядок сохраняется)."""
    return {
        "ids": list(ids),
        "constants": _constants(),
        "models": {model_id: _model_snapshot(model_id) for model_id in ids},
    }


def _universe() -> list[str]:
    """Все id, которые знает модуль, плюс заведомо неизвестные для fallback-веток."""
    ids: set[str] = set()
    ids |= set(m._FALLBACK_CATALOG)
    ids |= set(m.CURATED_ORDER)
    ids |= set(m.LEGACY_IDS)
    ids |= set(m.MODEL_PROFILES)
    ids |= set(m._REASONING_DEFAULTS)
    ids |= set(m.REASONING_NONE_MODELS)
    ids |= set(m.REASONING_NO_NONE_MODELS)
    ids |= set(m.ANTHROPIC_ADAPTIVE_REASONING_MODELS)
    ids |= set(m.GEMINI_REASONING_MODELS)
    ids |= set(m.GPT6_REASONING_MODELS)
    ids |= set(m.GPT6_NO_NONE_MODELS)
    ids |= set(m.SONNET_NO_MAX_MODELS)
    ids |= {"unknown/model-x"}
    return sorted(ids)


def test_models_behavior_matches_golden() -> None:
    golden = json.loads(FIXTURE.read_text(encoding="utf-8"))
    actual = json.loads(json.dumps(build_snapshot(golden["ids"]), ensure_ascii=False))
    assert actual == golden


if __name__ == "__main__":
    if "--regen" not in sys.argv:
        print("Использование: python tests/test_models_golden.py --regen")
        sys.exit(2)
    snapshot = build_snapshot(_universe())
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"Записано: {FIXTURE} ({len(snapshot['ids'])} id)")
