"""Общая нейтрализация служебных маркеров в недоверенных данных."""

from __future__ import annotations

# Последовательности, которыми содержимое файла или stdout может
# притвориться системным блоком или служебной обёрткой.
_SPOOF_MARKERS = (
    "[untrusted]",
    "[/untrusted]",
    "[/tool_result]",
    "[tool_result",
    "[КОНТЕКСТ СЕССИИ",
    "[WORK_STATE]",
    "[ПРОВЕРКА ИЗМЕНЕНИЙ]",
    "## Дополнительные проекты",
)


def _neutralize_spoofing(text: str) -> str:
    """Не дать содержимому притвориться системным маркером."""
    if not any(marker in text for marker in _SPOOF_MARKERS):
        return text
    for marker in _SPOOF_MARKERS:
        escaped = (
            marker.replace("[", "[ ", 1)
            if marker.startswith("[")
            else marker.replace("##", "# #", 1)
        )
        text = text.replace(marker, escaped)
    return text
