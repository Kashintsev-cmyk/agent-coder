"""Команды агента: рабочая папка на запись, остальное только чтение."""

from pathlib import Path

import pytest

from agent_coder import shell_runner as sr


def test_workspace_writable_rest_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(sr.SHELL_SANDBOX_ENV, raising=False)
    argv = sr.sandbox_argv(tmp_path, None, "touch x", "/bin/sh")
    assert argv[0] == sr.BWRAP
    joined = " ".join(argv)
    assert "--ro-bind / /" in joined
    assert f"--bind {tmp_path.resolve()} {tmp_path.resolve()}" in joined
    assert argv[-3:] == ["/bin/sh", "-c", "touch x"]
    assert argv[argv.index("--chdir") + 1] == str(tmp_path.resolve())


def test_worktree_git_dir_is_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(sr.SHELL_SANDBOX_ENV, raising=False)
    common = tmp_path / "main" / ".git"
    (common / "worktrees" / "wt").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {common / 'worktrees' / 'wt'}\n")
    assert f"--bind {common} {common}" in " ".join(
        sr.sandbox_argv(wt, None, "true", "/bin/sh")
    )


def test_switch_off_runs_plain_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(sr.SHELL_SANDBOX_ENV, "0")
    assert sr.sandbox_argv(tmp_path, None, "true", "/bin/sh") == [
        "/bin/sh",
        "-c",
        "true",
    ]
