"""Страж: CLI-команды в _handle_slash и CLI_COMMANDS совпадают.

Нормализация: берём первое слово имени, отбрасываем аргументы
(`<text>`, `[on|off]`, `[default|flex|priority]`). Алиасы (`exit/quit/q`,
`plan/act`) и `/continue` (обрабатывается вне _handle_slash) исключаются
из сравнения — они не отдельные команды.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "agent_coder" / "__main__.py"

# Алиасы и особые случаи, которые не считаем отдельными командами.
_ALIASES = {"exit", "quit", "q", "plan", "act"}
# /continue обрабатывается в REPL-цикле (строка ~116), не через _handle_slash.
_SPECIAL = {"continue"}


def _normalize(name: str) -> str | None:
    """Первое слово имени команды, без слэша и аргументов."""
    name = name.strip().lstrip("/")
    # отбрасываем аргументы: "/title <text>", "/yolo [on|off]" и т.п.
    word = re.split(r"[\s<\[\|]", name, maxsplit=1)[0].strip()
    if not word:
        return None
    return word.lower()


def _handled_commands() -> set[str]:
    """Команды из _handle_slash, нормализованные, без алиасов."""
    src = MAIN.read_text(encoding="utf-8")
    m = re.search(r"async def _handle_slash\(.*?\n(.*?)\ndef _print_help", src, re.S)
    if not m:
        raise AssertionError("_handle_slash не найден")
    body = m.group(1)
    names: set[str] = set()
    for m2 in re.finditer(r'cmd == "([^"]+)"', body):
        names.add(m2.group(1))
    for m2 in re.finditer(r"cmd in \(([^)]+)\)", body):
        for tok in re.findall(r'"([^"]+)"', m2.group(1)):
            names.add(tok)
    return names - _ALIASES - _SPECIAL


def _documented_commands() -> set[str]:
    """Команды из CLI_COMMANDS, нормализованные, без алиасов."""
    src = MAIN.read_text(encoding="utf-8")
    m = re.search(r"CLI_COMMANDS.*?= \((.*?)\n\)", src, re.S)
    if not m:
        raise AssertionError("CLI_COMMANDS не найден")
    names: set[str] = set()
    for m2 in re.finditer(r'\("([^"]+)"', m.group(1)):
        for part in m2.group(1).split(","):
            norm = _normalize(part)
            if norm:
                names.add(norm)
    return names - _ALIASES - _SPECIAL


def test_handled_commands_are_documented():
    handled = _handled_commands()
    documented = _documented_commands()
    missing = handled - documented
    assert not missing, f"в CLI_COMMANDS нет: {sorted(missing)}"


def test_documented_commands_are_handled():
    handled = _handled_commands()
    documented = _documented_commands()
    extra = documented - handled
    assert not extra, f"в CLI_COMMANDS лишние (нет в _handle_slash): {sorted(extra)}"
