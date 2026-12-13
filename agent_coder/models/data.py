"""Реестр моделей из JSON: `common.json` и `families/*.json`.

- `common.json` — общие списки: curated-порядок, legacy-id, уровни reasoning и
  verbosity, дефолты и имена reasoning-наборов.
- `families/*.json` — по одному файлу на семейство: модели (`info`), sampling-
  профиль, дефолты и членство в reasoning-наборах. Набор может включать модели
  из других семейств (например, `none_verified` содержит GPT-6 Luna).

Ошибка в данных падает при импорте с указанием файла и модели. Правила выбора
уровней (какие показывать в UI) остаются в `reasoning.py`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from agent_coder.models.base import ModelInfo

_ROOT = Path(__file__).resolve().parent
_FAMILIES_DIR = _ROOT / "families"

_COMMON_KEYS = frozenset(
    {
        "curated_order",
        "legacy_ids",
        "reasoning_levels",
        "default_reasoning",
        "verbosity_levels",
        "verbosity_settings_levels",
        "default_verbosity",
        "reasoning_sets",
        "default_model",
        "recommended_by_mode",
        "summary",
    }
)
_SUMMARY_KEYS = frozenset({"by_model"})
_FAMILY_KEYS = frozenset(
    {"family", "id_prefix", "reasoning_levels", "reasoning_sets", "models"}
)
_ENTRY_KEYS = frozenset(
    {
        "info",
        "profile",
        "default_reasoning",
        "default_verbosity",
        "service_tiers",
        "mode_fit",
        "history_token_limit",
        "history_token_limit_scope",
    }
)
_INFO_FIELDS = frozenset(f.name for f in fields(ModelInfo)) - {"id"}


def _read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: корень JSON должен быть объектом")
    return data


def _check_keys(where: str, data: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"{where}: неизвестные ключи {unknown}")


@dataclass(frozen=True)
class Registry:
    catalog: dict[str, ModelInfo]
    profiles: dict[str, dict[str, Any]]
    reasoning_defaults: dict[str, str]
    verbosity_defaults: dict[str, str]
    service_tiers: dict[str, tuple[str, ...]]
    reasoning_sets: dict[str, frozenset[str]]
    family_levels: dict[str, tuple[str, ...]]
    mode_fit: dict[str, list[str]]
    history_limits: dict[str, int]


def _load_registry(common: dict[str, Any]) -> Registry:
    set_names = frozenset(common["reasoning_sets"])
    members: dict[str, set[str]] = {name: set() for name in set_names}
    catalog: dict[str, ModelInfo] = {}
    profiles: dict[str, dict[str, Any]] = {}
    reasoning_defaults: dict[str, str] = {}
    verbosity_defaults: dict[str, str] = {}
    service_tiers: dict[str, tuple[str, ...]] = {}
    family_levels: dict[str, tuple[str, ...]] = {}
    mode_fit: dict[str, list[str]] = {}
    history_limits: dict[str, int] = {}

    for path in sorted(_FAMILIES_DIR.glob("*.json")):
        family = _read_json(path)
        _check_keys(path.name, family, _FAMILY_KEYS)
        if "id_prefix" in family:
            if "reasoning_levels" not in family:
                raise ValueError(f"{path.name}: id_prefix без reasoning_levels")
            family_levels[family["id_prefix"]] = tuple(family["reasoning_levels"])
        for name, ids in family.get("reasoning_sets", {}).items():
            if name not in set_names:
                raise ValueError(
                    f"{path.name}: неизвестный reasoning-набор {name!r} "
                    f"(объявлены в common.json: {sorted(set_names)})"
                )
            members[name].update(ids)
        for model_id, entry in family["models"].items():
            where = f"{path.name}:{model_id}"
            if model_id in catalog:
                raise ValueError(f"{where}: модель описана дважды")
            _check_keys(where, entry, _ENTRY_KEYS)
            if "info" not in entry:
                raise ValueError(f"{where}: нет блока info")
            _check_keys(f"{where}.info", entry["info"], _INFO_FIELDS)
            catalog[model_id] = ModelInfo(id=model_id, **entry["info"])
            if "profile" in entry:
                profiles[model_id] = dict(entry["profile"])
            if "default_reasoning" in entry:
                reasoning_defaults[model_id] = entry["default_reasoning"]
            if "default_verbosity" in entry:
                verbosity_defaults[model_id] = entry["default_verbosity"]
            if "service_tiers" in entry:
                service_tiers[model_id] = tuple(entry["service_tiers"])
            if "mode_fit" in entry:
                mode_fit[model_id] = list(entry["mode_fit"])
            if "history_token_limit" in entry:
                history_limits[model_id] = int(entry["history_token_limit"])

    return Registry(
        catalog=catalog,
        profiles=profiles,
        reasoning_defaults=reasoning_defaults,
        verbosity_defaults=verbosity_defaults,
        service_tiers=service_tiers,
        reasoning_sets={name: frozenset(ids) for name, ids in members.items()},
        family_levels=family_levels,
        mode_fit=mode_fit,
        history_limits=history_limits,
    )


def _check_refs(common: dict[str, Any], reg: Registry) -> None:
    """Все id в common.json и семействах должны существовать в каталоге.

    Опечатка в id — ошибка импорта, а не тихий fallback в рантайме.
    """
    summary = common["summary"]
    _check_keys("common.json:summary", summary, _SUMMARY_KEYS)
    summary_models = summary["by_model"]
    if not isinstance(summary_models, dict) or not summary_models:
        raise ValueError("common.json: summary.by_model должен быть непустым объектом")
    for source, summarizer in summary_models.items():
        if source not in reg.catalog or summarizer not in reg.catalog:
            raise ValueError(
                f"common.json: summary.by_model[{source!r}]={summarizer!r} нет в каталоге"
            )
        if summarizer != source:
            raise ValueError(
                f"common.json: summary.by_model[{source!r}] должна суммировать сама себя"
            )
    refs: dict[str, str] = {"default_model": common["default_model"]}
    for mode, mid in common["recommended_by_mode"].items():
        refs[f"recommended_by_mode[{mode!r}]"] = mid
    for where, mid in refs.items():
        if mid not in reg.catalog:
            raise ValueError(f"common.json: {where}={mid!r} нет в каталоге моделей")
    for mid in (*reg.mode_fit, *reg.history_limits):
        if mid not in reg.catalog:
            raise ValueError(f"семейства: {mid!r} нет в каталоге моделей")


_COMMON = _read_json(_ROOT / "common.json")
_check_keys("common.json", _COMMON, _COMMON_KEYS)
_REG = _load_registry(_COMMON)
_check_refs(_COMMON, _REG)

CURATED_ORDER: tuple[str, ...] = tuple(_COMMON["curated_order"])
DEFAULT_MODEL_ID: str = _COMMON["default_model"]
RECOMMENDED_MODEL_BY_MODE: dict[str, str] = dict(_COMMON["recommended_by_mode"])
SUMMARY_MODELS: dict[str, str] = dict(_COMMON["summary"]["by_model"])
MODEL_MODE_FIT: dict[str, list[str]] = _REG.mode_fit
MODEL_HISTORY_TOKEN_LIMIT_DEFAULTS: dict[str, int] = _REG.history_limits
LEGACY_IDS: frozenset[str] = frozenset(_COMMON["legacy_ids"])
REASONING_LEVELS: list[str] = list(_COMMON["reasoning_levels"])
DEFAULT_REASONING: str = _COMMON["default_reasoning"]
VERBOSITY_LEVELS: list[str] = list(_COMMON["verbosity_levels"])
VERBOSITY_SETTINGS_LEVELS: list[str] = list(_COMMON["verbosity_settings_levels"])
DEFAULT_VERBOSITY: str = _COMMON["default_verbosity"]

_FALLBACK_CATALOG: dict[str, ModelInfo] = _REG.catalog
MODEL_PROFILES: dict[str, dict[str, Any]] = _REG.profiles
_REASONING_DEFAULTS: dict[str, str] = _REG.reasoning_defaults
_VERBOSITY_DEFAULTS: dict[str, str] = _REG.verbosity_defaults
_SERVICE_TIERS: dict[str, tuple[str, ...]] = _REG.service_tiers
FAMILY_REASONING_LEVELS: dict[str, tuple[str, ...]] = _REG.family_levels

ANTHROPIC_ADAPTIVE_REASONING_MODELS: frozenset[str] = _REG.reasoning_sets["adaptive"]
GEMINI_REASONING_MODELS: frozenset[str] = _REG.reasoning_sets["gemini"]
GPT6_REASONING_MODELS: frozenset[str] = _REG.reasoning_sets["gpt6"]
GPT6_NO_NONE_MODELS: frozenset[str] = _REG.reasoning_sets["gpt6_no_none"]
REASONING_NO_NONE_MODELS: frozenset[str] = _REG.reasoning_sets["no_none"]
SONNET_NO_MAX_MODELS: frozenset[str] = _REG.reasoning_sets["no_max"]
REASONING_NONE_MODELS: frozenset[str] = _REG.reasoning_sets["none_verified"]
_REASONING_EFFORT_OVERRIDES: frozenset[str] = _REG.reasoning_sets["effort_override"]
OFF_VIA_BETWEEN_TOOLS_MODELS: frozenset[str] = _REG.reasoning_sets[
    "off_via_between_tools"
]
OFF_ONLY_WITH_EFFORT_UP_TO_HIGH_MODELS: frozenset[str] = _REG.reasoning_sets[
    "off_only_with_effort_up_to_high"
]
NO_FORCED_TOOL_CHOICE_MODELS: frozenset[str] = _REG.reasoning_sets[
    "no_forced_tool_choice"
]
NO_SAMPLING_PARAMS_MODELS: frozenset[str] = _REG.reasoning_sets["no_sampling_params"]


def get_profile(model_id: str) -> dict[str, Any] | None:
    """Профиль модели или None, если модели нет в MODEL_PROFILES.

    - dict (возможно пустой) — профиль авторитетен для sampling-параметров.
    - None — модель вне реестра: вызывающий использует legacy-поведение.

    Возвращается копия: мутация не задевает глобальный MODEL_PROFILES.
    """
    profile = MODEL_PROFILES.get(model_id)
    return dict(profile) if profile is not None else None
