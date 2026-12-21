"""Agent runtime public events, cross-interface admission and restart recovery."""

import asyncio
import os
from types import SimpleNamespace

import pytest

from agent_coder.agent.loop import LoopEvents, LoopResult
from agent_coder.agent.runtime import AgentTask, agent_owner
from agent_coder.llm.types import ToolCall
from agent_coder.tasks.journal import TaskConflict, TaskJournal


@pytest.mark.asyncio
async def test_agent_parallel_sessions_and_recovery():
    first = await AgentTask.begin(42, "one", "first", origin="telegram")
    second = await AgentTask.begin(42, "two", "second", origin="web")
    journal = TaskJournal()
    owner = agent_owner(42)
    try:
        with pytest.raises(TaskConflict):
            await AgentTask.begin(42, "one", "duplicate", origin="web")
        assert (await journal.agent_active(owner, "one"))["id"] == first.id
        assert (await journal.agent_active(owner, "two"))["id"] == second.id
        assert await journal.agent_active(agent_owner(43), "one") is None
        await first.emit("assistant", text="partial")
        # Simulate an abruptly lost process lease; no terminal event written.
        first.release()
        assert await journal.agent_active(owner, "one") is None
        row = await journal.read(first.id, owner)
        assert row["status"] == "interrupted"
        assert row["events"][1]["text"] == "partial"
        assert (await journal.read(second.id, owner))["status"] == "running"
        retry = await AgentTask.begin(42, "one", "retry", origin="web")
        await retry.finish("complete", LoopResult(completed=True, final_text="done"))
        assert (await journal.read(retry.id, owner))["output"] == "done"
        assert (
            len(await journal.recent_for_session(owner, "one", executor="agent")) == 2
        )
    finally:
        await first.finish("cancelled")
        await second.finish("cancelled")


@pytest.mark.asyncio
async def test_agent_events_and_approval_are_durable(monkeypatch):
    secret = "test-agent-secret-123456"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    task = await AgentTask.begin(42, "session", "prompt", origin="telegram")
    journal = TaskJournal()
    entered = asyncio.Event()
    release = asyncio.Event()
    captured = []

    async def approve(_call):
        entered.set()
        await release.wait()
        return True

    events = task.events(
        LoopEvents(
            on_assistant_text=captured.append,
            on_tool_call=lambda _: None,
            on_tool_result=lambda *_: None,
            on_usage=lambda _: None,
            on_error=lambda _: None,
            request_approval=approve,
        ),
        SimpleNamespace(workspace="/project"),
    )
    await events.on_assistant_text("public answer " + secret)
    await events.on_reasoning("summary " + secret)
    approval = asyncio.create_task(
        events.request_approval(ToolCall("call", "run_command", {"command": "echo ok"}))
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        row = await journal.read(task.id, task.owner)
        assert row["status"] == "waiting_approval"
        assert row["events"][-1]["type"] == "approval_required"
        assert row["events"][-1]["request_id"] == task.approval_id
        assert secret not in repr(row)
        release.set()
        assert await asyncio.wait_for(approval, 5)
        assert (await journal.read(task.id, task.owner))["status"] == "running"
        assert captured == ["public answer " + secret]
        await task.finish("complete", LoopResult(completed=True, final_text="final"))
        row = await journal.read(task.id, task.owner)
        assert row["status"] == "complete"
        assert row["output"] == "final"
    finally:
        release.set()
        await asyncio.gather(approval, return_exceptions=True)
        await task.finish("cancelled")


@pytest.mark.asyncio
async def test_agent_session_lease_is_not_inherited():
    task = await AgentTask.begin(42, "session", "prompt", origin="web")
    try:
        assert not os.get_inheritable(task._fd)
    finally:
        await task.finish("cancelled")
