"""Режимы работы агента. Единственное определение Mode (SSOT)."""

from __future__ import annotations

from enum import StrEnum


class Mode(StrEnum):
    PLAN = "plan"
    # Deprecated alias: режимы объединены в PLAN. Сохранён для совместимости импортов.
    ACT = "plan"
