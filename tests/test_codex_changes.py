import subprocess

import pytest

from agent_coder.codex.changes import LIMIT, inspect_git
from agent_coder.workspace_lock import acquire


@pytest.mark.asyncio
async def test_changes(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", *args],
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )

    git("init", "-q")
    for path in ["a", ".env", "config.key"]:
        (tmp_path / path).write_text("baseline\n")
    git("add", ".")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "fixture",
    )
    (tmp_path / ".env").write_text("private\n")
    (tmp_path / "a").write_text("visible\n")
    (tmp_path / "new").write_text("untracked text")
    git("config", "filter.probe.clean", "touch marker && cat")
    (tmp_path / ".gitattributes").write_text("a filter=probe\n")
    linked = tmp_path / "linked"
    git("worktree", "add", "--detach", str(linked))
    linked_lease = await acquire(linked)
    try:
        (linked / "a").write_text("linked change")
        (linked / ".env").write_text("hidden credential")
        diff = await inspect_git(linked, linked_lease, diff=True)
        assert "+linked change" in diff
        assert "hidden credential" not in diff
    finally:
        linked_lease.release()
    index = tmp_path / ".git/index"
    before = index.read_bytes()
    lease = await acquire(tmp_path)
    try:
        assert "?? new" in await inspect_git(tmp_path, lease)
        diff = await inspect_git(tmp_path, lease, diff=True)
        assert (
            "+visible" in diff
            and "private" not in diff
            and "untracked text" not in diff
        )
        assert index.read_bytes() == before
        assert not (tmp_path / "marker").exists()
        (tmp_path / "a").write_text("x" * LIMIT * 2)
        assert "обрезано" in await inspect_git(tmp_path, lease, diff=True)
        (tmp_path / ".git/objects/info/alternates").write_text("/outside")
        assert "недоступен" in await inspect_git(tmp_path, lease)
    finally:
        lease.release()
