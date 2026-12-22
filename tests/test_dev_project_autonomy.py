"""Automatic operations use the current independent Git project."""

from pathlib import Path

from agent_coder.isolated_tests import check_allowed


def test_primary_checkout_enabled_by_default(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    (project / "nested").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)

    assert check_allowed(project, True)
    assert not check_allowed(project, False)
    assert not check_allowed(project / "nested", True)
    assert not check_allowed(alias, True)


def test_separate_git_metadata_stays_outside_default_admission(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: /external/git\n")
    assert not check_allowed(tmp_path, True)
