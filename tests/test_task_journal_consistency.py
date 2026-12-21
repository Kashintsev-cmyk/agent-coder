"""Regression tests for the durable task lifecycle contract."""

import pytest

from agent_coder.tasks.journal import TaskJournal

OWNER = ("telegram", "123", "123")


@pytest.mark.asyncio
async def test_terminal_status_and_output_persist_together(tmp_path):
    path = tmp_path / "state.sqlite3"
    journal = TaskJournal(path)

    await journal.create(
        "task-1",
        OWNER,
        "codex",
        "session-1",
        "request-1",
        executor_task_id="executor-1",
    )
    await journal.set_status(
        "task-1",
        OWNER,
        "complete",
        output="Final result",
    )

    result = await TaskJournal(path).read("task-1", OWNER)

    assert result is not None
    assert result["status"] == "complete"
    assert result["output"] == "Final result"
    assert result["task_id"] == "task-1"
    assert result["session_id"] == "session-1"
    assert result["executor_task_id"] == "executor-1"
    assert result["executor"] == "codex"
    assert result["sequence"] == result["events"][-1]["id"]


@pytest.mark.asyncio
async def test_event_payload_cannot_override_identity(tmp_path):
    journal = TaskJournal(tmp_path / "state.sqlite3")

    await journal.create("task-1", OWNER, "agent", "session-1", "request-1")
    sequence = await journal.append(
        "task-1",
        OWNER,
        "assistant",
        {"id": -1, "type": "complete", "text": "Public message"},
    )

    result = await journal.read("task-1", OWNER, after=1)

    assert result is not None
    assert result["events"] == [
        {
            "id": sequence,
            "type": "assistant",
            "text": "Public message",
        }
    ]


@pytest.mark.asyncio
async def test_restart_recovers_only_matching_owner_and_executor(tmp_path):
    journal = TaskJournal(tmp_path / "state.sqlite3")
    foreign = ("telegram", "456", "456")
    await journal.create("codex-1", OWNER, "codex", "s1", "r1")
    await journal.create("agent-1", OWNER, "agent", "s2", "r2")
    await journal.create("foreign-1", foreign, "codex", "s1", "r1")
    await journal.create("finished-1", OWNER, "codex", "s3", "r3")
    await journal.update_output("codex-1", OWNER, "partial answer")
    await journal.set_status("codex-1", OWNER, "waiting_approval")
    await journal.set_status("finished-1", OWNER, "complete")
    assert await journal.interrupt_active(OWNER, "codex") == 1
    row = await TaskJournal(journal.path).read("codex-1", OWNER)
    assert row["status"] == "interrupted"
    assert row["output"] == "partial answer"
    assert row["events"][-1]["reason"] == "executor_restart"
    assert row["sequence"] == row["events"][-1]["id"]
    assert (await journal.read("agent-1", OWNER))["status"] == "running"
    assert (await journal.read("foreign-1", foreign))["status"] == "running"
    assert (await journal.read("finished-1", OWNER))["status"] == "complete"
    assert await journal.interrupt_active(OWNER, "codex") == 0
