import subprocess

import pytest

from agent_coder.codex.git_operations import operation, stage_paths
from agent_coder.workspace_lock import WorkspaceBusy, acquire


@pytest.mark.asyncio
async def test_worktree_stage_commit(tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    def git(*args, cwd=source):
        return subprocess.check_output(
            ["git", *args],
            cwd=cwd,
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (source / "app.py").write_text("old\n")
    git("add", "app.py")
    git("commit", "-qm", "initial")

    lease = await acquire(source)
    try:
        args = ["linked", "feature/test"]
        token, _ = await operation(source, lease, "worktree", args)
        await operation(source, lease, "worktree", args, expected=token)

        linked = tmp_path / "linked"
        assert (linked / "app.py").read_text() == "old\n"

        with pytest.raises(WorkspaceBusy):
            await acquire(linked)
    finally:
        lease.release()

    lease = await acquire(linked)
    try:
        (linked / "app.py").write_text("new\n")
        token, _ = await operation(linked, lease, "stage", ["app.py"])
        await operation(linked, lease, "stage", ["app.py"], expected=token)

        token, preview = await operation(linked, lease, "commit", ["update app"])
        assert "app.py" in preview

        (linked / "app.py").write_text("later change\n")
        git("add", "app.py", cwd=linked)

        with pytest.raises(RuntimeError, match="индекс изменились"):
            await operation(linked, lease, "commit", ["update app"], expected=token)

        token, _ = await operation(linked, lease, "commit", ["update app"])
        await operation(linked, lease, "commit", ["update app"], expected=token)

        assert git("log", "-1", "--format=%s", cwd=linked).strip() == b"update app"
        assert (source / "app.py").read_text() == "old\n"
    finally:
        lease.release()


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "config.key",
        "../outside",
        "/etc/passwd",
        ".git/config",
        "credentials.json",
    ],
)
def test_stage_rejects_unsafe_paths(tmp_path, name):
    with pytest.raises(ValueError):
        stage_paths(tmp_path, [name])


def test_stage_digest_detects_changes(tmp_path):
    from agent_coder.codex.git_operations import stage_digest

    path = tmp_path / "app.py"
    path.write_text("before")
    before = stage_digest(tmp_path, ["app.py"])

    path.write_text("after")
    assert stage_digest(tmp_path, ["app.py"]) != before

    path.unlink()
    assert stage_digest(tmp_path, ["app.py"]) != before


def test_stage_digest_rejects_symlink(tmp_path):
    from agent_coder.codex.git_operations import stage_digest

    target = tmp_path / "target.py"
    target.write_text("content")
    (tmp_path / "link.py").symlink_to(target)

    with pytest.raises(ValueError):
        stage_digest(tmp_path, ["link.py"])


@pytest.mark.asyncio
async def test_isolated_git_mutations(tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    def git(*args, cwd=source):
        return subprocess.check_output(
            ["git", *args],
            cwd=cwd,
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (source / "app.py").write_text("original\n")
    git("add", "app.py")
    git("commit", "-qm", "initial")
    git("pack-refs", "--all")

    config_file = source / ".git/config"
    original = config_file.read_text()
    config_file.write_text(original + "\n[invalid\n")

    linked = tmp_path / "isolated"
    try:
        lease = await acquire(source)
        try:
            args = ["isolated", "feature/isolated"]
            token, _ = await operation(source, lease, "worktree", args)
            await operation(source, lease, "worktree", args, expected=token)
        finally:
            lease.release()

        lease = await acquire(linked)
        try:
            (linked / "app.py").write_text("updated\n")
            token, _ = await operation(linked, lease, "stage", ["app.py"])
            await operation(linked, lease, "stage", ["app.py"], expected=token)

            token, _ = await operation(linked, lease, "commit", ["isolated commit"])
            await operation(
                linked,
                lease,
                "commit",
                ["isolated commit"],
                expected=token,
            )
        finally:
            lease.release()
    finally:
        config_file.write_text(original)

    assert git("log", "-1", "--format=%s", cwd=linked).strip() == b"isolated commit"
    assert git("log", "-1", "--format=%s").strip() == b"initial"


@pytest.mark.asyncio
async def test_initial_managed_commit(tmp_path):
    subprocess.run(
        ["git", "init", "-q", str(tmp_path)],
        check=True,
    )
    (tmp_path / "app.py").write_text("hello\n")

    lease = await acquire(tmp_path)
    try:
        token, _ = await operation(tmp_path, lease, "stage", ["app.py"])
        await operation(tmp_path, lease, "stage", ["app.py"], expected=token)
        token, _ = await operation(tmp_path, lease, "commit", ["first"])
        await operation(tmp_path, lease, "commit", ["first"], expected=token)
    finally:
        lease.release()

    assert (
        subprocess.check_output(
            ["git", "log", "-1", "--format=%s"], cwd=tmp_path
        ).strip()
        == b"first"
    )
