#!/usr/bin/env python3
"""Сгенерировать docs/COMMANDS.md из commands_registry.

Запуск: python scripts/gen_commands_doc.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_coder.telegram.commands_registry import CATEGORIES, COMMANDS  # noqa: E402

STATIC_TAIL = """
## Отличия от инструментов агента

У агента есть `tools/read_file.py`, `tools/search.py`, `tools/git.py` — он
вызывает их сам, тратя токены LLM. Команды `/read`, `/grep`, `/diff`,
`/status`, `/log` — для **пользователя**: быстро глянуть срез без запуска
агента. Если нужен анализ (а не просмотр) — просите агента.

## Отложено

`/show`, `/tree`, `/find`, `/recent`, `/todo` — второй заход, если первые
пять приживутся.
"""


def render() -> str:
    lines = [
        "# Команды Telegram-бота",
        "",
        "Источник истины — `agent_coder/telegram/commands_registry.py`.",
        "Файл сгенерирован: `python scripts/gen_commands_doc.py`.",
        "Не редактировать вручную — изменения затрутся.",
        "",
    ]
    for cat, title in CATEGORIES.items():
        specs = [s for s in COMMANDS if s.category == cat]
        if not specs:
            continue
        lines.append(f"## {title}")
        lines.append("")
        lines.append("| Команда | Что делает | Лимит | Модуль |")
        lines.append("|---|---|---|---|")
        for s in specs:
            usage = s.usage or f"/{s.name}"
            lines.append(
                f"| `{usage}` | {s.short} | {s.limits or '—'} | `{s.module}` |"
            )
        lines.append("")
    return "\n".join(lines) + STATIC_TAIL


if __name__ == "__main__":
    out = ROOT / "docs" / "COMMANDS.md"
    out.write_text(render(), encoding="utf-8")
    print(f"written {out}")
