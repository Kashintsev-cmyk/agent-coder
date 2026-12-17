"""Regression tests for owner-granted autonomy, shared tools, and review import."""

import subprocess
from unittest.mock import AsyncMock

import pytest

from agent_coder.autonomy_grants import grant_new_clone, granted, revoke
from agent_coder.codex.git_operations import operation
from agent_coder.codex.integration import integrate
from agent_coder.config import config
from agent_coder.isolated_tests import check_allowed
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
    async with hold(source) as lease:
        args = ["clone", "feature/refactor"]
        token, _ = await operation(source, lease, "isolate", args)
        await operation(source, lease, "isolate", args, expected=token)
    clone = tmp_path / "clone"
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


def test_grant_is_revocable_and_identity_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "state")
    monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
    path = tmp_path / "clone"
    repo(path)
    assert not check_allowed(path, True)
    grant_new_clone(path)
    assert granted(path)
    assert check_allowed(path, True)
    assert not check_allowed(path, False)
    revoke(path)
    assert not granted(path)
    grant_new_clone(path)
    path.rename(tmp_path / "old")
    repo(path)
    assert not granted(path)


@pytest.mark.asyncio
async def test_agent_tools_require_matching_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "state")
    monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
    source, clone, _, _ = await copies(tmp_path)
    grant_new_clone(clone)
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
        revoke(clone)
        assert (
            await autonomous._check({"check": "pytest"}, context)
        ).status == ToolStatus.ERROR


@pytest.mark.asyncio
async def test_broad_checks_do_not_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "state")
    monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
    _, clone, _, _ = await copies(tmp_path)
    grant_new_clone(clone)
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
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "state")
    monkeypatch.setenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
    _, clone, _, _ = await copies(tmp_path)
    grant_new_clone(clone)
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


@pytest.mark.asyncio
async def test_codex_activation_new_session(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent_coder.telegram import git_operations as tg
    from agent_coder.workspace_lock import directory_key

    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "state")
    source, clone, _, _ = await copies(tmp_path)
    requested = tg.Selection("codex", "source-session", source)
    selected = AsyncMock(return_value=requested)
    manager = SimpleNamespace(
        workspaces=[clone],
        can_write=lambda path: path == clone,
        create_session=AsyncMock(return_value=SimpleNamespace(id="new-session")),
    )
    monkeypatch.setattr(tg, "selected", selected)
    monkeypatch.setattr(tg, "write_allowed", lambda path: path == clone)
    monkeypatch.setattr(tg.rt, "manager", lambda: manager)
    monkeypatch.setattr(tg.rt, "owner", lambda chat: chat)
    set_project, set_session = Mock(), Mock()
    monkeypatch.setattr(tg.state, "set_project", set_project)
    monkeypatch.setattr(tg.state, "set_codex_session", set_session)
    msg = SimpleNamespace(chat=SimpleNamespace(id=1))
    identity = (directory_key(clone), directory_key(clone / ".git"))
    assert await tg.activate_clone(msg, requested, clone, identity) == "home"
    manager.create_session.assert_awaited_once_with(1, clone)
    set_project.assert_called_once_with(1, clone)
    set_session.assert_called_once_with(1, "new-session")
    assert granted(clone)


@pytest.mark.asyncio
async def test_activation_changed_selection_does_not_grant(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent_coder.telegram import git_operations as tg
    from agent_coder.workspace_lock import directory_key

    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "state")
    source, clone, _, _ = await copies(tmp_path)
    requested = tg.Selection("codex", "source-session", source)
    selected = AsyncMock(
        side_effect=[requested, tg.Selection("agent", "other", source)]
    )
    manager = SimpleNamespace(
        workspaces=[clone],
        can_write=lambda path: path == clone,
        create_session=AsyncMock(return_value=SimpleNamespace(id="new-session")),
    )
    monkeypatch.setattr(tg, "selected", selected)
    monkeypatch.setattr(tg, "write_allowed", lambda path: path == clone)
    monkeypatch.setattr(tg.rt, "manager", lambda: manager)
    monkeypatch.setattr(tg.rt, "owner", lambda chat: chat)
    set_project = Mock()
    monkeypatch.setattr(tg.state, "set_project", set_project)
    msg = SimpleNamespace(chat=SimpleNamespace(id=1))
    identity = (directory_key(clone), directory_key(clone / ".git"))
    with pytest.raises(ValueError):
        await tg.activate_clone(msg, requested, clone, identity)
    set_project.assert_not_called()
    assert not granted(clone)
