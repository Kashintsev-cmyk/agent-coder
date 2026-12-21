"""Regression coverage for independent clones and offline bounded checks."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent_coder import isolated_tests
from agent_coder.codex import client as client_module
from agent_coder.codex.client import CodexClient
from agent_coder.codex.git_operations import local_checkpoint, operation, secret_path
from agent_coder.workspace_env import project_temp_env
from agent_coder.workspace_lock import acquire, git_layout


def git(path, *args):
    return subprocess.check_output(
        ["/usr/bin/git", "-C", str(path), *args],
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
        text=True,
    ).strip()


def repository(path):
    path.mkdir()
    git(path, "init", "-q")
    (path / "app.py").write_text("baseline\n")
    git(path, "add", "app.py")
    git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.org",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "base",
    )
    return git(path, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_independent_clone(tmp_path):
    source = tmp_path / "source"
    head = repository(source)
    (source / "app.py").write_text("dirty\n")
    (source / ".env").write_text("untracked-secret")
    git(source, "config", "filter.probe.clean", "touch marker && cat")
    lease = await acquire(source)
    try:
        args = ["clone", "feature/refactor"]
        token, _ = await operation(source, lease, "isolate", args)
        assert not (tmp_path / "clone").exists()
        await operation(source, lease, "isolate", args, expected=token)
    finally:
        lease.release()
    clone = tmp_path / "clone"
    assert git_layout(clone) == (clone / ".git", clone / ".git")
    assert git(clone, "rev-parse", "HEAD") == head
    assert git(clone, "branch", "--show-current") == "feature/refactor"
    assert (clone / "app.py").read_text() == "baseline\n"
    assert (source / "app.py").read_text() == "dirty\n"
    assert not (clone / ".env").exists()
    assert not (clone / ".git/objects/info/alternates").exists()
    assert "filter.probe" not in (clone / ".git/config").read_text()
    assert git(clone, "remote") == ""
    lease = await acquire(clone)
    other = await acquire(source)
    try:
        (clone / "app.py").write_text("new\n")
        token, _ = await operation(clone, lease, "stage", ["app.py"])
        await operation(clone, lease, "stage", ["app.py"], expected=token)
        token, _ = await operation(clone, lease, "commit", ["change"])
        await operation(clone, lease, "commit", ["change"], expected=token)
        assert git(source, "rev-parse", "HEAD") == head
        assert git(clone, "rev-parse", "HEAD") != head
    finally:
        other.release()
        lease.release()


@pytest.mark.asyncio
async def test_clone_rejects_tracked_secret(tmp_path):
    source = tmp_path / "source"
    repository(source)
    (source / ".env").write_text("private")
    git(source, "add", ".env")
    git(
        source,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.org",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "secret",
    )
    lease = await acquire(source)
    try:
        with pytest.raises(ValueError):
            await operation(source, lease, "isolate", ["clone", "test"])
    finally:
        lease.release()


def test_private_temp(tmp_path):
    env = project_temp_env(tmp_path)
    assert Path(env["TMPDIR"]).is_dir()
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
    assert secret_path(".codex-work/tmp/log")
    assert (tmp_path / ".codex-work/.gitignore").read_text() == "*\n"
    assert project_temp_env(tmp_path) == env


def test_private_temp_rejects_symlink(tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".codex-work").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        project_temp_env(project)
    assert not (target / "tmp").exists()


def test_offline_command(tmp_path, monkeypatch):
    source = tmp_path / "source"
    repository(source)
    venv = source / ".venv/bin"
    venv.mkdir(parents=True)
    # A dummy executable is enough for construction; no actual test code run.
    executable = venv / "python"
    executable.write_text("fixture")
    fake = tmp_path / "bwrap"
    fake.touch()
    monkeypatch.setattr(isolated_tests, "BWRAP", fake)
    args = isolated_tests.command(source, "pytest")
    assert "--unshare-net" in args
    assert "--unshare-pid" in args
    assert "--clearenv" in args
    assert "--die-with-parent" in args
    assert "--share-net" not in args
    assert "--bind" not in args
    assert ["--ro-bind", str(source), str(source)] == args[
        args.index(str(source)) - 1 : args.index(str(source)) + 2
    ]
    assert args[-1] == "--basetemp=/tmp/pytest"
    with pytest.raises(ValueError):
        isolated_tests.command(source, "sh")
    (source / ".env").write_text("private")
    with pytest.raises(ValueError):
        isolated_tests.command(source, "pytest")


@pytest.mark.asyncio
async def test_service_checks_use_one_filtered_working_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "source"
    repository(source)
    (source / "app.py").write_text("edited\n")
    (source / "new.py").write_text("new\n")
    (source / ".env").write_text("private")
    (source / ".gitignore").write_text("ignored.py\n")
    (source / "ignored.py").touch()
    venv = source / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").touch()
    fake = tmp_path / "bwrap"
    fake.touch()
    monkeypatch.setattr(isolated_tests, "SERVICE_WORKSPACE", source)
    monkeypatch.setattr(isolated_tests, "BWRAP", fake)
    calls = []

    async def run(workspace, lease, check, timeout, *, snapshot):
        calls.append((check, snapshot))
        assert (snapshot / "app.py").read_text() == "edited\n"
        assert (snapshot / "new.py").read_text() == "new\n"
        for name in (".env", ".git", ".codex-work", "ignored.py"):
            assert not (snapshot / name).exists()
        argv = isolated_tests.command(workspace, check, snapshot=snapshot)
        mount = argv.index(str(snapshot))
        assert argv[mount - 1 : mount + 2] == ["--ro-bind", str(snapshot), str(source)]
        assert "--unshare-net" in argv
        return True, "ok"

    monkeypatch.setattr(isolated_tests, "_run", run)
    lease = await acquire(source)
    try:
        assert await isolated_tests.run_suite(source, lease, "pytest") == (True, "ok")
    finally:
        lease.release()

    snapshot = calls[0][1]
    assert calls == [("preflight", snapshot), ("pytest", snapshot)]
    assert not snapshot.exists()


@pytest.mark.asyncio
async def test_preflight_failure_stops_tests(tmp_path, monkeypatch):
    run = AsyncMock(return_value=(False, "blocked"))
    monkeypatch.setattr(isolated_tests, "_run", run)
    lease = await acquire(tmp_path)
    try:
        ok, output = await isolated_tests.run_suite(tmp_path, lease, "pytest")
        assert not ok and "blocked" in output
        run.assert_awaited_once_with(tmp_path, lease, "preflight", 15)
    finally:
        lease.release()


def test_test_tool_requires_exact_write_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", str(tmp_path))
    assert isolated_tests.check_allowed(tmp_path, True)
    assert not isolated_tests.check_allowed(tmp_path, False)
    assert not isolated_tests.check_allowed(tmp_path / "child", True)


@pytest.mark.asyncio
async def test_local_checkpoint_optin(tmp_path, monkeypatch):
    source = tmp_path / "source"
    head = repository(source)
    git(source, "switch", "-c", "feature/test")
    (source / "app.py").write_text("new\n")
    lease = await acquire(source)
    try:
        monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
        with pytest.raises(ValueError):
            await local_checkpoint(source, lease, ["app.py"], "change")
        monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", str(source))
        git(source, "add", "app.py")
        with pytest.raises(ValueError):
            await local_checkpoint(source, lease, ["app.py"], "change")
        git(source, "reset", "HEAD", "--", "app.py")
        result = await local_checkpoint(source, lease, ["app.py"], "change")
        assert "commit" in result
        assert git(source, "rev-parse", "HEAD") != head
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_dynamic_check_bound_to_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", str(tmp_path))
    lease = await acquire(tmp_path)
    try:
        client = CodexClient(tmp_path, Path(sys.executable), write=True, lease=lease)
        client.thread_id = "thread"
        client.turn_id = "turn"
        client._ready.set()
        send = AsyncMock()
        run = AsyncMock(return_value=(True, "preflight passed"))
        monkeypatch.setattr(client._io, "send", send)
        monkeypatch.setattr(client_module, "run_suite", run)
        message = {
            "id": 8,
            "params": {
                "threadId": "thread",
                "turnId": "wrong",
                "tool": "agent_coder_check",
                "arguments": {"check": "preflight"},
            },
        }
        await client._managed_check(message)
        run.assert_not_awaited()
        message["params"]["turnId"] = "turn"
        message["params"]["arguments"]["path"] = "/etc"
        await client._managed_check(message)
        run.assert_not_awaited()
        del message["params"]["arguments"]["path"]
        await client._managed_check(message)
        run.assert_awaited_once_with(tmp_path, lease, "preflight")
        assert send.call_args.args[0]["result"]["success"] is True
        monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
        await client._managed_check(message)
        assert send.call_args.args[0]["result"]["success"] is False
        run.assert_awaited_once()
    finally:
        lease.release()
