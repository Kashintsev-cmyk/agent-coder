"""Regression tests for workspace-bound tools and review import."""

import subprocess
from unittest.mock import AsyncMock

import pytest

from agent_coder.codex.integration import integrate
from agent_coder.tools import autonomous, run_checks
from agent_coder.tools import git as git_tools
from agent_coder.tools.registry import ToolContext, ToolStatus
from agent_coder.workspace_lock import acquire, hold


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


def commit(path, message):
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
        message,
    )
    return git(path, "rev-parse", "HEAD")


def repo(path):
    path.mkdir()
    git(path, "init", "-q", "--initial-branch=main")
    (path / "app.py").write_text("BASE\n")
    git(path, "add", "app.py")
    return commit(path, "base")


async def copies(tmp_path):
    source = tmp_path / "source"
    base = repo(source)
    clone = tmp_path / "clone"
    git(source, "clone", "--no-local", str(source), str(clone))
    git(clone, "switch", "-c", "feature/refactor")
    (clone / "app.py").write_text("TIP\n")
    git(clone, "add", "app.py")
    tip = commit(clone, "change")
    return source, clone, base, tip


@pytest.mark.asyncio
async def test_review_import_does_not_checkout(tmp_path):
    source, clone, base, tip = await copies(tmp_path)
    # A dirty production working copy stays untouched; no hook/config is imported.
    (source / "app.py").write_text("UNCOMMITTED\n")
    (source / ".env").write_text("private\n")
    git(clone, "config", "core.hooksPath", str(tmp_path / "untrusted"))
    async with hold(source) as lease:
        token, preview = await integrate(source, lease, ["clone", "ready"])
        assert "review/ready" in preview
        assert "review/ready" not in git(source, "branch", "--list")
        assert git(source, "rev-parse", "HEAD") == base
        await integrate(source, lease, ["clone", "ready"], expected=token)
        with pytest.raises(ValueError):
            await integrate(source, lease, ["clone", "ready"], expected=token)
    assert git(source, "rev-parse", "review/ready") == tip
    assert git(source, "rev-parse", "HEAD") == base
    assert git(source, "branch", "--show-current") == "main"
    assert (source / "app.py").read_text() == "UNCOMMITTED\n"
    assert (source / ".env").read_text() == "private\n"
    assert git(clone, "rev-parse", "HEAD") == tip
    assert git(source, "remote") == ""


@pytest.mark.asyncio
async def test_review_rejects_stale_tip(tmp_path):
    source, clone, base, _ = await copies(tmp_path)
    async with hold(source) as lease:
        token, _ = await integrate(source, lease, ["clone", "ready"])
        (clone / "app.py").write_text("NEW\n")
        git(clone, "add", "app.py")
        commit(clone, "new")
        with pytest.raises(ValueError):
            await integrate(source, lease, ["clone", "ready"], expected=token)
    assert git(source, "rev-parse", "HEAD") == base
    assert "review/ready" not in git(source, "branch", "--list")


@pytest.mark.asyncio
async def test_review_rejects_dirty_clone_and_busy_clone(tmp_path):
    source, clone, _, _ = await copies(tmp_path)
    async with hold(source) as lease:
        other = await acquire(clone)
        try:
            with pytest.raises(RuntimeError):
                await integrate(source, lease, ["clone", "ready"])
        finally:
            other.release()
        (clone / "app.py").write_text("DIRTY\n")
        with pytest.raises(ValueError):
            await integrate(source, lease, ["clone", "ready"])


@pytest.mark.asyncio
async def test_review_rejects_secret_history(tmp_path):
    source, clone, _, _ = await copies(tmp_path)
    (clone / ".env").write_text("secret")
    git(clone, "add", ".env")
    commit(clone, "add")
    git(clone, "rm", ".env")
    commit(clone, "remove")
    async with hold(source) as lease:
        with pytest.raises(ValueError):
            await integrate(source, lease, ["clone", "ready"])


@pytest.mark.asyncio
async def test_review_rejects_diverged_source(tmp_path):
    source, _, _, _ = await copies(tmp_path)
    (source / "app.py").write_text("DIVERGED\n")
    git(source, "add", "app.py")
    commit(source, "advance")
    async with hold(source) as lease:
        with pytest.raises(ValueError):
            await integrate(source, lease, ["clone", "ready"])


@pytest.mark.asyncio
async def test_agent_tools_require_matching_lease(tmp_path, monkeypatch):
    source, clone, _, _ = await copies(tmp_path)
    context = ToolContext(workspace=str(clone))
    run = AsyncMock(return_value=(True, "green"))
    monkeypatch.setattr(autonomous, "run_suite", run)
    assert (
        await autonomous._check({"check": "pytest"}, context)
    ).status == ToolStatus.ERROR
    async with hold(source):
        assert (
            await autonomous._check({"check": "pytest"}, context)
        ).status == ToolStatus.ERROR
    run.assert_not_awaited()
    async with hold(clone) as lease:
        assert (
            await autonomous._check({"check": "pytest", "path": "/etc"}, context)
        ).status == ToolStatus.ERROR
        run.assert_not_awaited()
        assert (
            await autonomous._check({"check": "pytest"}, context)
        ).status == ToolStatus.SUCCESS_NO_CHANGE
        run.assert_awaited_once_with(clone, lease, "pytest")
        (clone / "app.py").write_text("CHECKPOINT\n")
        out = await autonomous._checkpoint(
            {"files": ["app.py"], "message": "new"}, context
        )
        assert out.status == ToolStatus.SUCCESS_CHANGED
        assert not out.changed_paths
        assert (
            await git_tools._commit_result({"message": "no"}, context)
        ).status == ToolStatus.ERROR
        assert (await git_tools._push_result({}, context)).status == ToolStatus.ERROR


@pytest.mark.asyncio
async def test_broad_checks_do_not_fallback(tmp_path, monkeypatch):
    _, clone, _, _ = await copies(tmp_path)
    ctx = ToolContext(workspace=str(clone))
    shell = AsyncMock(side_effect=RuntimeError("host shell not allowed"))
    run = AsyncMock(return_value=(False, "preflight blocked"))
    monkeypatch.setattr(run_checks, "run_shell", shell)
    monkeypatch.setattr(run_checks, "run_suite", run)
    async with hold(clone) as lease:
        out = await run_checks._execute_result({}, ctx)
        assert out.status == ToolStatus.ERROR
        assert "preflight blocked" in out.output
        run.assert_awaited_once_with(clone, lease, "preflight")
    shell.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_diff_refuses_secret_and_ignores_git_config(tmp_path, monkeypatch):
    _, clone, _, _ = await copies(tmp_path)
    ctx = ToolContext(workspace=str(clone))
    marker = tmp_path / "executed"
    # A malicious repository's custom diff must not run.
    git(clone, "config", "diff.external", f"touch {marker}")
    (clone / "app.py").write_text("DIFF\n")
    async with hold(clone):
        out = await git_tools._diff_result({}, ctx)
        assert out.status == ToolStatus.SUCCESS_NO_CHANGE
        assert "DIFF" in out.output
        assert not marker.exists()
        (clone / ".env").write_text("credential")
        git(clone, "add", ".env")
        out = await git_tools._diff_result({"staged": True}, ctx)
        assert out.status == ToolStatus.ERROR
        assert "credential" not in out.output
