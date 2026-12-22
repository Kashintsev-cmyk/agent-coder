"""Страж: реестр команд соответствует хендлерам.

Расхождение = красный тест. Добавил команду — добавь CommandSpec
в commands_registry.py; удалил — убери оттуда.
"""

from __future__ import annotations

import re
from pathlib import Path

from agent_coder.telegram.commands_registry import CATEGORIES, COMMANDS

ROOT = Path(__file__).resolve().parents[1]
HANDLERS = ROOT / "agent_coder" / "telegram" / "handlers"


def _handler_commands() -> set[str]:
    names: set[str] = set()
    rx = re.compile(r'Command\("([^"]+)"\)')
    for f in HANDLERS.glob("*.py"):
        names.update(rx.findall(f.read_text(encoding="utf-8", errors="replace")))
    return names


def _handler_has_start() -> bool:
    for f in HANDLERS.glob("*.py"):
        if "CommandStart()" in f.read_text(encoding="utf-8", errors="replace"):
            return True
    return False


def test_every_handler_command_in_registry():
    registered = {s.name for s in COMMANDS}
    for name in _handler_commands():
        assert name in registered, (
            f"команда /{name} есть в handlers, но не в commands_registry.py"
        )


def test_every_registry_command_has_handler():
    handler_names = _handler_commands()
    for spec in COMMANDS:
        if spec.is_start:
            assert _handler_has_start(), (
                "/start в реестре, но CommandStart() не найден в handlers"
            )
        else:
            assert spec.name in handler_names, (
                f"команда /{spec.name} в реестре, но нет "
                f'Command("{spec.name}") в handlers'
            )


def test_categories_valid():
    for spec in COMMANDS:
        assert spec.category in CATEGORIES, (
            f"/{spec.name}: неизвестная категория {spec.category!r}"
        )


def test_removed_manual_commands_are_not_registered():
    retired = {
        "isolate",
        "autonomy",
        "stage",
        "commit",
        "push",
        "worktree",
        "integrate",
        "test",
        "bootstrap",
    }
    assert retired.isdisjoint(spec.name for spec in COMMANDS)
    assert retired.isdisjoint(_handler_commands())
