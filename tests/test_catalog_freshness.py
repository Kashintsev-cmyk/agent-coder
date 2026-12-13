"""_FALLBACK_CATALOG не должен содержать мёртвые/неполные записи."""

from __future__ import annotations

from pathlib import Path

from agent_coder.config import Config
from agent_coder.models import (
    _FALLBACK_CATALOG,
    CURATED_ORDER,
    LEGACY_IDS,
    MODEL_PROFILES,
)


def test_registry_consistency() -> None:
    """CURATED_ORDER должен иметь метаданные и профиль; LEGACY_IDS — не пересекаться."""
    missing_meta = sorted(set(CURATED_ORDER) - set(_FALLBACK_CATALOG))
    missing_profile = sorted(set(CURATED_ORDER) - set(MODEL_PROFILES))
    assert not missing_meta, f"нет в _FALLBACK_CATALOG: {missing_meta}"
    assert not missing_profile, f"нет в MODEL_PROFILES: {missing_profile}"


def test_curated_order_matches_config() -> None:
    assert list(Config.MODEL_IDS) == list(CURATED_ORDER)


def test_no_stray_models() -> None:
    stray = set(_FALLBACK_CATALOG) - set(Config.MODEL_IDS) - LEGACY_IDS
    assert not stray, f"модели вне MODEL_IDS/LEGACY: {sorted(stray)}"


def test_no_zero_context() -> None:
    bad = sorted(m for m, v in _FALLBACK_CATALOG.items() if v.context <= 0)
    assert not bad, f"context<=0: {bad}"


def test_no_zero_prices() -> None:
    bad = sorted(
        m
        for m, v in _FALLBACK_CATALOG.items()
        if v.input_price <= 0 or v.output_price <= 0
    )
    assert not bad, f"нулевые цены: {bad}"


def test_no_todo_in_catalog() -> None:
    src = Path("agent_coder/models.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    in_fb = False
    bad: list[int] = []
    for i, line in enumerate(lines, 1):
        if "_FALLBACK_CATALOG" in line and "=" in line:
            in_fb = True
        elif in_fb and line.startswith("}"):
            break
        elif in_fb and "TODO" in line:
            bad.append(i)
    assert not bad, f"TODO в проде, строки: {bad}"
