import sys
from pathlib import Path

import pytest

from agent_coder.codex.manager import CodexSessionManager, Conflict
from agent_coder.codex.models import OwnerRef
from agent_coder.codex.protocol import CodexError, check_thread, policy, sandbox_policy


def test_policy(tmp_path):
    result = {
        **policy(tmp_path),
        "modelProvider": "openai",
        "thread": {"id": "a"},
        "sandbox": sandbox_policy(True),
    }
    assert check_thread(result, tmp_path, True) == "a"
    with pytest.raises(CodexError):
        check_thread(result, tmp_path)
    for k, v in [
        ("networkAccess", True),
        ("excludeSlashTmp", False),
        ("excludeTmpdirEnvVar", False),
        ("writableRoots", ["/"]),
    ]:
        result["sandbox"] = {**sandbox_policy(True), k: v}
        with pytest.raises(CodexError):
            check_thread(result, tmp_path, True)


@pytest.mark.asyncio
async def test_explicit_and_volatile(tmp_path):
    owner = OwnerRef("a", "b", "c")
    other = tmp_path / "other"
    other.mkdir()

    def manager():
        return CodexSessionManager(
            tmp_path / "db", Path(sys.executable), [tmp_path, other], writable={other}
        )

    async with manager() as mgr:
        a = await mgr.create_session(owner, tmp_path)
        with pytest.raises(Conflict):
            await mgr.set_write(owner, a.id, True)
        b = await mgr.create_session(owner, other)
        assert not mgr.writing(b.id)
        await mgr.set_write(owner, b.id, True)
        assert mgr.writing(b.id)
    async with manager() as mgr:
        assert not mgr.writing(b.id)


@pytest.mark.asyncio
async def test_dynamic_workspace_roots(tmp_path, monkeypatch):
    owner = OwnerRef("a", "b", "c")
    root = tmp_path / "bots"
    root.mkdir()
    first = root / "first"
    first.mkdir()
    outside = tmp_path / "bots-other"
    outside.mkdir()
    protected = root / "protected"
    protected.mkdir()
    state = protected / "sessions"

    from agent_coder.config import config
    from agent_coder.telegram.handlers.shared import _list_projects as discover

    monkeypatch.setattr(config, "TELEGRAM_PROJECTS_DIRS", [root])

    async with CodexSessionManager(
        state,
        Path(sys.executable),
        discover(),
        writable={root},
        workspace_provider=discover,
        protected_paths={state},
    ) as mgr:
        assert mgr.can_write(first)
        assert not mgr.can_write(outside)
        assert not mgr.can_write(protected)

        new = root / "new-project"
        new.mkdir()

        assert new in mgr.workspaces
        assert new in mgr.writable

        session = await mgr.create_session(owner, new)
        assert not mgr.writing(session.id)

        await mgr.set_write(owner, session.id, True)
        assert mgr.writing(session.id)

        link = root / "escape"
        link.symlink_to(outside, target_is_directory=True)
        assert not mgr.can_write(link)

        new.rmdir()
        assert new not in mgr.workspaces
        assert not mgr.can_write(new)


def test_empty_write_roots(tmp_path):
    project = tmp_path / "project"
    project.mkdir()

    mgr = CodexSessionManager(
        tmp_path / "db",
        Path(sys.executable),
        [project],
    )

    assert not mgr.can_write(project)
    assert not mgr.writable


@pytest.mark.parametrize("both", [False, True])
async def test_production_catalog(tmp_path, monkeypatch, both):
    import json
    from unittest.mock import Mock

    from agent_coder.telegram import codex_runtime as rt
    from agent_coder.telegram import control_menu
    from agent_coder.telegram import executor_state as state
    from agent_coder.telegram.handlers import shared

    root, other, home, second = [
        tmp_path / n for n in ("bots", "bots-other", "profile", "second")
    ]
    for p in (root, other, home, second):
        p.mkdir(mode=0o700)
    agent = root / "agent-coder"
    external = other / "external"
    agent.mkdir()
    external.mkdir()
    (root / "escape").symlink_to(home)
    (root / "broken").symlink_to(tmp_path / "missing")
    (root / "loop").symlink_to(root / "loop")
    monkeypatch.setattr(
        rt.config,
        "TELEGRAM_PROJECTS_DIRS",
        [root, other, tmp_path / "missing", root / "loop"],
    )
    monkeypatch.setattr(rt.config, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(rt.config, "TELEGRAM_USER_ID", 42)
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "prefs")
    monkeypatch.setattr(control_menu.tg_state, "STATE_PATH", tmp_path / "agent")
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_CODEX_BINARY", sys.executable)
    monkeypatch.setenv(
        "TELEGRAM_CODEX_PROFILES",
        json.dumps({"default": str(home), "two": str(second)}),
    )
    monkeypatch.setenv(
        "TELEGRAM_CODEX_WRITE_WORKSPACES",
        str(root) + (":" + str(other) if both else ""),
    )
    discover = Mock(wraps=shared._list_projects)
    monkeypatch.setattr(shared, "_list_projects", discover)
    state.set_executor(42, "codex")
    await rt.startup()
    try:
        mgr = rt.manager()
        owner = rt.owner(42)
        assert set(mgr.workspaces) == {agent, external}
        assert mgr.can_write(external) is both
        session = await mgr.create_session(owner, agent)
        for i in range(35):
            (root / f"aaa{i}").mkdir()
        assert len(mgr.workspaces) == 37
        discover.reset_mock()
        assert agent in mgr.writable
        discover.assert_called_once()
        await mgr.set_write(owner, session.id, True)
        mgr.select_profile("two")
        assert not mgr.writing(session.id)
        mgr.select_profile("default")
        assert not mgr.writing(session.id)
        state.set_codex_session(42, session.id)
        discover.reset_mock()
        _, kb = await control_menu.screen(42, "projects")
        assert any(
            b.callback_data == "ui:projects:1"
            for row in kb.inline_keyboard
            for b in row
        )
        discover.assert_called_once()
        await mgr.set_write(owner, session.id, True)
        agent.rmdir()
        with pytest.raises(Conflict):
            await mgr.submit(owner, session.id, "x", request_id="gone")
        agent.mkdir()
        with pytest.raises(Conflict):
            await mgr.submit(owner, session.id, "x", request_id="replaced")
        _, kb = await control_menu.screen(42, "sessions")
        assert all(
            session.id not in b.callback_data for row in kb.inline_keyboard for b in row
        )
    finally:
        await rt.shutdown()


async def test_replacement_during_git(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from agent_coder.codex import manager
    from agent_coder.codex.models import TaskStatus
    from agent_coder.telegram.handlers import shared

    root = tmp_path / "bots"
    root.mkdir()
    (root / ".git").mkdir()
    project = root / "nested"
    project.mkdir()
    monkeypatch.setattr(shared.config, "TELEGRAM_PROJECTS_DIRS", [root])
    owner = OwnerRef("a", "b", "c")

    async def swap(path, lease):
        path.rename(tmp_path / "old")
        path.mkdir()
        with pytest.raises(RuntimeError):
            lease.checked_cwd(path)
        return ""

    monkeypatch.setattr(manager, "inspect_git", swap)
    client = Mock()
    monkeypatch.setattr(manager, "CodexClient", client)
    async with CodexSessionManager(
        tmp_path / "db",
        Path(sys.executable),
        [tmp_path / "gone"],
        workspace_provider=shared._list_projects,
        writable={root},
    ) as mgr:
        session = await mgr.create_session(owner, project)
        await mgr.set_write(owner, session.id, True)
        from agent_coder.codex.limits import QuotaAction, QuotaDecision

        async def quota_available():
            return QuotaDecision(QuotaAction.ALLOW, 100, "quota_available")

        mgr._quota_decision_locked = quota_available

        handle = await mgr.submit(owner, session.id, "hello", request_id="swap")
        assert (await handle.wait()).status == TaskStatus.UNKNOWN
        assert (tmp_path / "old").exists()
        client.assert_not_called()


def test_protected_intersections(tmp_path):
    project = tmp_path / "agent-coder"
    project.mkdir()
    for protected in (project / "sessions", project / ".codex", project, tmp_path):
        mgr = CodexSessionManager(
            tmp_path / "db",
            Path(sys.executable),
            [project],
            writable={tmp_path},
            protected_paths={protected},
        )
        assert not mgr.can_write(project)


def test_offline_repair(tmp_path):
    import json

    from scripts.repair_session_paths import repair

    old, new = tmp_path / "old", tmp_path / "new"
    new.mkdir()
    (new / "a").touch()
    (new / "escape").symlink_to(Path(__file__))
    backup = tmp_path / "backup"
    key = str(old / "a")
    data = {
        "id": "s",
        "messages": [key],
        "work_state": {"done": [key]},
        "read_paths": {key: "hash", str(old / "escape"): "x"},
    }
    path = new / "s.json"
    path.write_text(json.dumps(data))
    assert repair(old, new) == (1, 1)
    assert json.loads(path.read_text()) == data
    assert repair(old, new, backup) == (1, 1)
    assert json.loads((backup / path.name).read_text()) == data
    data["read_paths"][str(new / "a")] = data["read_paths"].pop(key)
    assert json.loads(path.read_text()) == data


async def test_legacy_directory_pin_and_transport(tmp_path):
    from agent_coder.codex.transport import Transport
    from agent_coder.workspace_lock import acquire

    owner = OwnerRef("a", "b", "c")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    path = repo / "sub"
    path.mkdir()
    binary = Path(sys.executable)

    def manager():
        return CodexSessionManager(tmp_path / "db", binary, [path], writable={path})

    async with manager() as mgr:
        root = repo.stat()
        legacy = await mgr._store.create_session(
            owner, path, workspace_key=f"{root.st_dev}:{root.st_ino}"
        )
        bound = await mgr.get_session(owner, legacy.id)
        assert bound.directory_key and bound.workspace_key == legacy.workspace_key
        lease = await acquire(path)
        try:
            transport = Transport(path, binary)
            path.rename(repo / "previous")
            path.mkdir()
            with pytest.raises(CodexError, match="lease"):
                await transport.start(lease)
            assert transport.proc is None
        finally:
            lease.release()
    async with manager() as mgr:
        with pytest.raises(Conflict):
            await mgr.set_write(owner, legacy.id, True)
