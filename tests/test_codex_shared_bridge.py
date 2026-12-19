"""Tests for cross-interface Codex task access."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder.codex.task_state import TaskRegistry
from agent_coder.telegram import codex_bridge, codex_runtime


@pytest.fixture
def shared(monkeypatch):
    registry = TaskRegistry()
    snapshot = registry.start(
        100, "default", "session-a", "task-a", "request-a", "Test prompt"
    )

    snapshot.update_output("Partial answer ")
    snapshot.reasoning("Public summary")

    mgr = SimpleNamespace(profile="default")
    session = SimpleNamespace(id="session-a", profile_id="default")

    monkeypatch.setattr(codex_runtime.config, "TELEGRAM_USER_ID", 100)
    monkeypatch.setattr(codex_runtime, "task_registry", registry)
    monkeypatch.setattr(codex_runtime, "manager", lambda: mgr)
    monkeypatch.setattr(codex_runtime, "cancel", AsyncMock(return_value=True))

    bridge = codex_bridge.Bridge()
    monkeypatch.setattr(bridge, "codex_session", AsyncMock(return_value=session))

    return SimpleNamespace(
        bridge=bridge,
        registry=registry,
        snapshot=snapshot,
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
            "type": "reasoning",
            "text": "Public summary",
        }
    ]

    assert await action(shared, "events", after=0) == result
    assert (await action(shared, "events", after=1))["events"] == []


@pytest.mark.asyncio
async def test_shared_completed_snapshot(shared):
    shared.snapshot.finish("completed", "Final answer")

    result = await action(shared, "events")

    assert result["status"] == "completed"
    assert result["output"] == "Final answer"


@pytest.mark.asyncio
async def test_shared_cancel(shared):
    assert await action(shared, "cancel") == {"ok": True}

    codex_runtime.cancel.assert_awaited_once_with(100, "task-a")


@pytest.mark.asyncio
async def test_shared_cancel_finished_rejected(shared):
    shared.snapshot.finish("completed", "Done")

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


def test_shared_active_discovery(shared):
    assert shared.bridge.runtime_snapshot(shared.session) is shared.snapshot

    shared.snapshot.finish("completed", "Done")

    assert shared.bridge.runtime_snapshot(shared.session) is None


def test_shared_active_discovery_wrong_profile(shared):
    shared.session.profile_id = "other"

    assert shared.bridge.runtime_snapshot(shared.session) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["events", "cancel", "approval"])
async def test_shared_registry_owner_isolation(shared, op):
    foreign = shared.registry.start(
        200, "default", "session-a", "foreign-task", "foreign-request", "Foreign prompt"
    )
    shared.task_id = "cx:runtime:" + foreign.task_id

    with pytest.raises(codex_bridge.RpcError):
        await action(shared, op, user=100)

    shared.bridge.codex_session.assert_not_awaited()
    codex_runtime.cancel.assert_not_awaited()
