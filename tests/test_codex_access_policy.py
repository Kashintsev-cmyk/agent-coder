"""Regression checks for persistent Codex access preferences."""

import subprocess
import sys
from pathlib import Path

import pytest

from agent_coder.codex.errors import Conflict
from agent_coder.codex.manager import CodexSessionManager
from agent_coder.codex.models import OwnerRef
from agent_coder.codex.store import SessionStore


@pytest.mark.asyncio
async def test_write_default_and_readonly_survive_restart(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    owner = OwnerRef("telegram", "1", "1")
    state = tmp_path / "state"
    kwargs = {"writable": {project}, "default_write": True}

    async with CodexSessionManager(
        state, Path(sys.executable), [project], **kwargs
    ) as manager:
        session = await manager.create_session(owner, project)
        another = await manager.create_session(owner, project)
        assert session.write_enabled
        assert manager.writing(session.id)
        await manager.set_write(owner, session.id, False)
        assert not manager.writing(session.id)
        assert manager.writing(another.id)

    async with CodexSessionManager(
        state, Path(sys.executable), [project], **kwargs
    ) as manager:
        assert not (await manager.get_session(owner, session.id)).write_enabled
        assert (await manager.get_session(owner, another.id)).write_enabled
        assert not manager.writing(session.id)
        assert manager.writing(another.id)
        await manager.set_write(owner, session.id, True)
        assert manager.writing(session.id)


@pytest.mark.asyncio
async def test_protected_repo_and_linked_worktree_readonly(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    protected = root / "protected"
    protected.mkdir()
    linked = root / "linked"
    independent = root / "independent"
    independent.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-C", str(protected), *args],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git(
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=Test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    git("worktree", "add", "-b", "linked", str(linked))
    alias = root / "alias"
    alias.symlink_to(protected, target_is_directory=True)
    owner = OwnerRef("telegram", "1", "1")

    async with CodexSessionManager(
        tmp_path / "state",
        Path(sys.executable),
        [protected, linked, independent],
        writable={root},
        protected_repositories={protected},
        default_write=True,
    ) as manager:
        assert not manager.can_write(protected)
        assert not manager.can_write(alias)
        assert not manager.can_write(linked)
        assert manager.can_write(independent)
        for path in (protected, linked):
            session = await manager.create_session(owner, path)
            assert not session.write_enabled
            with pytest.raises(Conflict):
                await manager.set_write(owner, session.id, True)
        session = await manager.create_session(owner, independent)
        assert manager.writing(session.id)


@pytest.mark.asyncio
async def test_store_default_is_readonly(tmp_path):
    owner = OwnerRef("telegram", "1", "1")
    project = tmp_path / "project"
    project.mkdir()
    async with SessionStore(tmp_path / "state.sqlite3") as store:
        session = await store.create_session(owner, project, workspace_key="1:1")
        assert not session.write_enabled
