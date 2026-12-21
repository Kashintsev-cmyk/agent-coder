"""Tests for cross-interface Codex task access."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from agent_coder.tasks.journal import TaskJournal
from agent_coder.telegram import codex_bridge, codex_runtime


@pytest_asyncio.fixture
async def shared(monkeypatch, tmp_path):
    monkeypatch.setattr(codex_runtime.config, "SESSIONS_DIR", tmp_path)

    journal = TaskJournal()
    identity = ("telegram", "100", "100")

    await journal.create(
        "task-a",
        identity,
        "codex",
        "session-a",
        "request-a",
        executor_task_id="task-a",
        metadata={"profile": "default", "prompt": "Test prompt"},
    )
    await journal.update_output("task-a", identity, "Partial answer ")
    await journal.append(
        "task-a",
        identity,
        "reasoning",
        {"text": "Public summary"},
    )

    mgr = SimpleNamespace(profile="default")
    session = SimpleNamespace(id="session-a", profile_id="default")

    monkeypatch.setattr(codex_runtime.config, "TELEGRAM_USER_ID", 100)
    monkeypatch.setattr(codex_runtime, "manager", lambda: mgr)
    monkeypatch.setattr(codex_runtime, "cancel", AsyncMock(return_value=True))

    bridge = codex_bridge.Bridge()
    monkeypatch.setattr(bridge, "codex_session", AsyncMock(return_value=session))

    return SimpleNamespace(
        bridge=bridge,
        journal=journal,
        identity=identity,
        manager=mgr,
        session=session,
        task_id="cx:runtime:task-a",
    )


async def action(shared, op, user=100, **kwargs):
    return await shared.bridge.action(
        codex_runtime,
        user,
        op,
        {"task_id": shared.task_id, **kwargs},
    )


@pytest.mark.asyncio
async def test_shared_events(shared):
    result = await action(shared, "events", after=0)

    assert result["status"] == "running"
    assert result["output"] == "Partial answer "
    assert result["pending_approvals"] == []
    assert result["events"] == [
        {
            "id": 1,
            "type": "created",
            "executor": "codex",
            "profile": "default",
            "prompt": "Test prompt",
        },
        {
            "id": 2,
            "type": "reasoning",
            "text": "Public summary",
        },
    ]

    assert await action(shared, "events", after=0) == result
    assert (await action(shared, "events", after=1))["events"] == [result["events"][1]]
    assert (await action(shared, "events", after=2))["events"] == []


@pytest.mark.asyncio
async def test_shared_completed_snapshot(shared):
    await shared.journal.set_status(
        "task-a", shared.identity, "complete", output="Final answer"
    )

    result = await action(shared, "events")

    assert result["status"] == "complete"
    assert result["output"] == "Final answer"


@pytest.mark.asyncio
async def test_shared_cancel(shared):
    assert await action(shared, "cancel") == {"ok": True}

    codex_runtime.cancel.assert_awaited_once_with(100, "task-a")


@pytest.mark.asyncio
async def test_shared_cancel_finished_rejected(shared):
    await shared.journal.set_status(
        "task-a", shared.identity, "complete", output="Done"
    )

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, "cancel")

    codex_runtime.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_cancel_unavailable(shared):
    codex_runtime.cancel.return_value = False

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, "cancel")


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["events", "cancel", "approval"])
async def test_shared_owner_isolation(shared, op):
    with pytest.raises(PermissionError):
        await action(shared, op, user=200)

    shared.bridge.codex_session.assert_not_awaited()
    codex_runtime.cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["events", "cancel", "approval"])
async def test_shared_profile_isolation(shared, op):
    shared.manager.profile = "other"

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, op)

    shared.bridge.codex_session.assert_not_awaited()
    codex_runtime.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_session_profile_mismatch(shared):
    shared.session.profile_id = "other"

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, "events")


@pytest.mark.asyncio
async def test_shared_approval_rejected(shared):
    with pytest.raises(codex_bridge.RpcError):
        await action(shared, "approval")

    codex_runtime.cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [-1, True, "1", None, 1.5])
async def test_shared_invalid_cursor(shared, cursor):
    with pytest.raises(codex_bridge.RpcError):
        await action(shared, "events", after=cursor)


@pytest.mark.asyncio
async def test_shared_missing_task(shared):
    shared.task_id = "cx:runtime:missing"

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, "events")


@pytest.mark.asyncio
async def test_shared_active_discovery(shared):
    snapshot = await shared.bridge.runtime_snapshot(shared.session)
    assert snapshot is not None
    assert snapshot["task_id"] == "task-a"
    assert snapshot["request_id"] == "request-a"
    assert snapshot["status"] == "running"

    await shared.journal.set_status(
        "task-a", shared.identity, "complete", output="Done"
    )

    assert await shared.bridge.runtime_snapshot(shared.session) is None


@pytest.mark.asyncio
async def test_shared_active_discovery_wrong_profile(shared):
    shared.session.profile_id = "other"

    assert await shared.bridge.runtime_snapshot(shared.session) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["events", "cancel", "approval"])
async def test_shared_journal_owner_isolation(shared, op):
    await shared.journal.create(
        "foreign-task",
        ("telegram", "200", "200"),
        "codex",
        "session-a",
        "foreign-request",
        executor_task_id="foreign-task",
        metadata={"profile": "default", "prompt": "Foreign prompt"},
    )
    shared.task_id = "cx:runtime:foreign-task"

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, op, user=100)

    shared.bridge.codex_session.assert_not_awaited()
    codex_runtime.cancel.assert_not_awaited()
