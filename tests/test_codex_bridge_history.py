"""History revision integration with the Codex Web Bridge."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder.codex.history import History
from agent_coder.codex.task_state import TaskRegistry
from agent_coder.telegram import codex_bridge, codex_runtime


@pytest.fixture
def history_context(tmp_path, monkeypatch):
    store = History(tmp_path / "private" / "history.sqlite3")
    registry = TaskRegistry()
    bridge = codex_bridge.Bridge()

    session = SimpleNamespace(
        id="session-a",
        profile_id="default",
    )

    manager = SimpleNamespace(profile="default")

    monkeypatch.setattr(codex_bridge.config, "TELEGRAM_USER_ID", 100)
    monkeypatch.setattr(codex_bridge, "history_store", lambda: store)
    monkeypatch.setattr(codex_runtime, "task_registry", registry)
    monkeypatch.setattr(codex_runtime, "manager", lambda: manager)
    monkeypatch.setattr(bridge, "codex_session", AsyncMock(return_value=session))
    monkeypatch.setattr(bridge, "session_json", AsyncMock(return_value={}))

    return bridge, store, registry


async def detail(bridge):
    return await bridge.action(
        codex_runtime,
        100,
        "detail",
        {"session_id": "cx:session-a"},
    )


@pytest.mark.asyncio
async def test_detail_returns_history_revision(history_context):
    bridge, store, _ = history_context

    store.record("100", "default", "session-a", "r1", "prompt", "answer")

    result = await detail(bridge)

    assert result["history_error"] is False
    assert result["active_task"] is None
    assert result["session"]["active_task_id"] is None
    assert (
        result["messages"]
        == store.read_with_revision("100", "default", "session-a", include_ids=True)[0]
    )
    assert result["session"]["history_revision"] == store.revision(
        "100", "default", "session-a"
    )


@pytest.mark.asyncio
async def test_detail_excludes_active_request(history_context):
    bridge, store, registry = history_context

    store.record("100", "default", "session-a", "r1", "first", "answer")
    store.record("100", "default", "session-a", "r2", "active", "reply")

    registry.start(100, "default", "session-a", "task-a", "r2", "active")

    result = await detail(bridge)

    assert result["messages"] == [
        {"role": "user", "content": "first", "request_id": "r1"},
        {"role": "assistant", "content": "answer", "request_id": "r1"},
    ]
    assert result["active_task"]["id"] == "cx:runtime:task-a"
    assert result["session"]["active_task_id"] == result["active_task"]["id"]
    assert result["session"]["history_revision"] == store.revision(
        "100", "default", "session-a"
    )


@pytest.mark.asyncio
async def test_detail_history_unavailable(history_context, monkeypatch):
    bridge, store, _ = history_context

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("History unavailable")

    monkeypatch.setattr(store, "read_with_revision", unavailable)

    result = await detail(bridge)

    assert result["history_error"] is True
    assert result["messages"] == []
    assert result["session"]["history_revision"] is None


@pytest.mark.asyncio
async def test_detail_keeps_task_identity_during_completion(
    history_context, monkeypatch
):
    bridge, store, registry = history_context

    snapshot = registry.start(100, "default", "session-a", "task-a", "r1", "prompt")

    original = store.read_with_revision

    async def complete_during_serialization(*args, **kwargs):
        snapshot.finish("completed", "answer")
        return {}

    monkeypatch.setattr(bridge, "session_json", complete_during_serialization)

    store.record("100", "default", "session-a", "r1", "prompt", "answer")

    result = await detail(bridge)

    assert snapshot.finished
    assert result["active_task"]["id"] == "cx:runtime:task-a"
    assert result["session"]["active_task_id"] == result["active_task"]["id"]
    assert result["messages"] == []
    assert (
        result["session"]["history_revision"]
        == original("100", "default", "session-a")[1]
    )
