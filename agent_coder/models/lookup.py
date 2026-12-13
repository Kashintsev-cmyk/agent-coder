"""Поиск моделей через `model_catalog.catalog` (fallback → cache → api).

Импорт `model_catalog` отложен внутрь функций: `model_catalog` сам импортирует
этот пакет, и прямой импорт дал бы цикл.
"""

from __future__ import annotations

from agent_coder.models.base import CAPABILITIES, ModelInfo


def find_model(model_id: str) -> ModelInfo | None:
    """Модель по id из ``model_catalog.catalog`` (fallback → cache → api)."""
    from agent_coder.model_catalog import catalog

    return catalog.get(model_id)


def get_model_name(model_id: str) -> str:
    """Имя модели из ``model_catalog.catalog`` или сам id, если нет."""
    m = find_model(model_id)
    return m.name if m else model_id


def supports(model_id: str, cap: str) -> bool:
    """True, если у модели включён флаг cap.

    Для НЕизвестной модели — False. Неизвестный cap → ValueError.
    """
    if cap not in CAPABILITIES:
        raise ValueError(f"unknown capability: {cap!r}")
    m = find_model(model_id)
    if m is None:
        return False
    return bool(getattr(m, cap))


def capabilities(model_id: str) -> list[str]:
    """Отсортированный список включённых capability-имён; [] для неизвестной."""
    if find_model(model_id) is None:
        return []
    return sorted(c for c in CAPABILITIES if supports(model_id, c))
