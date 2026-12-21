"""Проекты без службы: проверки и коммиты агента в основной папке."""

from pathlib import Path

import pytest

from agent_coder import isolated_tests as it


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv(it.DEV_AUTONOMY_ENV, raising=False)
    script = tmp_path / ".local" / "bin" / "botproject"
    script.parent.mkdir(parents=True)
    script.write_text("x=1\nSERVICES={'prod':['prod-bot']}\n")
    for name in ("dev", "prod", "dev--copy"):
        (tmp_path / "bots" / name / ".git").mkdir(parents=True)
    return tmp_path


def test_dev_project_allowed(home: Path) -> None:
    assert it._development_project(home / "bots" / "dev")


def test_service_project_rejected_and_copy_requires_grant(home: Path) -> None:
    assert not it._development_project(home / "bots" / "prod")
    assert not it._development_project(home / "bots" / "dev--copy")


def test_missing_services_map_fails_closed(home: Path) -> None:
    (home / ".local" / "bin" / "botproject").unlink()
    assert not it._development_project(home / "bots" / "dev")


def test_malformed_services_map_fails_closed(home: Path) -> None:
    script = home / ".local" / "bin" / "botproject"
    script.write_text("SERVICES={'dev': 'not-a-list'}\\n")
    assert not it._development_project(home / "bots" / "dev")


def test_outside_roots_and_worktrees_not_allowed(home: Path) -> None:
    other = home / "elsewhere" / "dev"
    (other / ".git").mkdir(parents=True)
    assert not it._development_project(other)
    worktree = home / "bots" / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /x\n")
    assert not it._development_project(worktree)


def test_switch_off(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(it.DEV_AUTONOMY_ENV, "0")
    assert not it._development_project(home / "bots" / "dev")
