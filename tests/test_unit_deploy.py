"""Инварианты deploy/agent-coder-bot.service (Workspace-write).

Статический тест unit-файла: без systemd, только grep по содержимому.
Защищает от регрессий hardening при правках unit.
"""

from __future__ import annotations

from pathlib import Path

UNIT = Path(__file__).resolve().parent.parent / "deploy" / "agent-coder-bot.service"


def _unit() -> str:
    return UNIT.read_text(encoding="utf-8")


def test_unit_exists():
    assert UNIT.is_file()


def _active_lines() -> str:
    """Unit без комментариев: только действующие директивы."""
    text = _unit()
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def test_m6_no_docker_supplementary_group():
    """M6: docker-группа = root-эквивалент через socket, не должна быть."""
    assert "SupplementaryGroups=docker" not in _active_lines()
    assert "M6" in _unit()  # комментарий-объяснение остаётся


def test_workspace_write_protection():
    lines = set(_active_lines().splitlines())
    assert {
        "ProtectHome=read-only",
        "ProtectSystem=strict",
        "NoNewPrivileges=true",
    } <= lines
    assert "ReadWritePaths=-/home/botuser/bots" in lines
    project = "/home/botuser/bots/agent-coder"
    assert {line for line in lines if line.startswith("ReadOnlyPaths=")} == {
        f"ReadOnlyPaths={project}/.env",
        f"ReadOnlyPaths={project}/.venv",
    }


def test_external_state_and_profile_writable():
    lines = set(_active_lines().splitlines())
    assert "ReadWritePaths=/home/botuser/.agent-coder/sessions" in lines
    assert "ReadWritePaths=/home/botuser/.codex" in lines
    assert "ReadWritePaths=/home/botuser/bots/agent-coder/sessions" not in lines
