import subprocess

import pytest

from agent_coder.codex import git_operations as ops
from agent_coder.workspace_lock import acquire


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), *args],
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def commit(path, name="app.py"):
    (path / name).write_text("test\n")
    git(path, "add", name)
    git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "test",
    )
    return git(path, "rev-parse", "HEAD")


def repository(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "feature")
    git(path, "remote", "add", "origin", "git@github.com:owner/project.git")
    commit(path)
    return path


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/owner/project",
        "git@evil.example:owner/project.git",
        "git@github.com:owner/../project",
        "git@github.com:owner/project;sh",
        "ext::sh -c id",
        "git@github.com:owner/project\n",
        "ssh://git@github.com:2222/owner/project",
    ],
)
def test_unsafe_destinations(value):
    with pytest.raises(ValueError):
        ops.github_origin(value)


def test_github_ssh_normalization():
    assert ops.github_origin("git@github.com:owner/project.git") == (
        "git@github.com:owner/project.git"
    )
    assert ops.github_origin("ssh://git@github.com/owner/project") == (
        "git@github.com:owner/project.git"
    )


@pytest.fixture
def remote(tmp_path, monkeypatch):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    calls = []
    original = ops.run_git

    async def fake_network(path, lease, clean, *args, **kwargs):
        if not kwargs.get("ssh"):
            return await original(path, lease, clean, *args, **kwargs)
        calls.append(args)
        assert args[0] in {"ls-remote", "push"}
        assert args[-2] == "git@github.com:owner/project.git"
        # Only in this test: substitute a local bare repository for GitHub.
        local_args = (*args[:-2], str(bare), args[-1])
        result = subprocess.run(
            ["git", "--git-dir", str(clean), *local_args],
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError("test Git command failed")
        return result.stdout

    monkeypatch.setattr(ops, "run_git", fake_network)
    return bare, calls


@pytest.mark.asyncio
async def test_confirmed_push(tmp_path, remote):
    path = repository(tmp_path)
    bare, calls = remote
    lease = await acquire(path)
    try:
        token, preview = await ops.operation(path, lease, "push", [])
        head = git(path, "rev-parse", "HEAD")
        assert head in preview and "refs/heads/feature" in preview
        assert all(call[0] != "push" for call in calls)
        await ops.operation(path, lease, "push", [], expected=token)
        assert git(bare, "rev-parse", "refs/heads/feature") == head
        push = calls[-1]
        assert push[-1] == f"{head}:refs/heads/feature"
        assert "--no-force" in push and "--no-verify" in push
        assert not any(arg.startswith("--force") for arg in push)
        with pytest.raises(RuntimeError):
            await ops.operation(path, lease, "push", [], expected=token)
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_changed_head_and_destination(tmp_path, remote):
    path = repository(tmp_path)
    _, calls = remote
    lease = await acquire(path)
    try:
        token, _ = await ops.operation(path, lease, "push", [])
        commit(path, "second.py")
        with pytest.raises(RuntimeError):
            await ops.operation(path, lease, "push", [], expected=token)
        token, _ = await ops.operation(path, lease, "push", [])
        git(path, "config", "remote.origin.pushurl", "git@github.com:owner/other.git")
        with pytest.raises(ValueError):
            await ops.operation(path, lease, "push", [], expected=token)
        assert all(call[0] != "push" for call in calls)
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_secret_history_and_no_force_arg(tmp_path, remote):
    path = repository(tmp_path)
    _, calls = remote
    commit(path, ".env")
    git(path, "rm", ".env")
    git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "remove",
    )
    lease = await acquire(path)
    try:
        with pytest.raises(ValueError):
            await ops.operation(path, lease, "push", ["--force"])
        with pytest.raises(ValueError, match="секрет"):
            await ops.operation(path, lease, "push", [])
        assert all(call[0] != "push" for call in calls)
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_fast_forward_and_divergence(tmp_path, remote):
    path = repository(tmp_path)
    bare, calls = remote
    lease = await acquire(path)
    try:
        token, _ = await ops.operation(path, lease, "push", [])
        await ops.operation(path, lease, "push", [], expected=token)
        first = git(path, "rev-parse", "HEAD")
        commit(path, "second.py")
        token, _ = await ops.operation(path, lease, "push", [])
        await ops.operation(path, lease, "push", [], expected=token)
        published = git(bare, "rev-parse", "refs/heads/feature")
        git(path, "reset", "--hard", first)
        commit(path, "divergent.py")
        before = len([call for call in calls if call[0] == "push"])
        with pytest.raises(RuntimeError):
            await ops.operation(path, lease, "push", [])
        assert len([call for call in calls if call[0] == "push"]) == before
        assert git(bare, "rev-parse", "refs/heads/feature") == published
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_remote_change_invalidates_confirmation(tmp_path, remote):
    path = repository(tmp_path)
    bare, calls = remote
    lease = await acquire(path)
    try:
        token, _ = await ops.operation(path, lease, "push", [])
        head = git(path, "rev-parse", "HEAD")
        # A separate process publishes the branch before the user confirms.
        git(path, "push", str(bare), f"{head}:refs/heads/feature")
        with pytest.raises(RuntimeError, match="изменились"):
            await ops.operation(path, lease, "push", [], expected=token)
        assert all(call[0] != "push" for call in calls)
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_ssh_transport_environment(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    path = repository(tmp_path)
    lease = await acquire(path)
    try:
        stdout = asyncio.StreamReader()
        stdout.feed_eof()
        spawn = AsyncMock(
            return_value=SimpleNamespace(
                stdout=stdout, wait=AsyncMock(return_value=0), returncode=0
            )
        )
        monkeypatch.setattr(ops, "spawn", spawn)
        await ops.run_git(
            path,
            lease,
            path / ".git",
            "ls-remote",
            "--refs",
            "--",
            "git@github.com:owner/project.git",
            "refs/heads/feature",
            ssh=True,
        )
        env = spawn.call_args.kwargs["env"]
        assert env["GIT_ALLOW_PROTOCOL"] == "ssh"
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert "StrictHostKeyChecking=yes" in env["GIT_SSH_COMMAND"]
        assert "-F /dev/null" in env["GIT_SSH_COMMAND"]
        assert "SSH_AUTH_SOCK" not in env
        with pytest.raises(ValueError):
            await ops.run_git(path, lease, path / ".git", "fetch", ssh=True)
    finally:
        lease.release()
