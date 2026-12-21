"""Regression tests for durable task state, replacing the unused RAM registry."""

import pytest

from agent_coder.tasks.journal import TaskConflict, TaskJournal

OWNER = ("telegram", "1", "1")


@pytest.mark.asyncio
async def test_paged_events_remain_available_after_completion(tmp_path):
    journal = TaskJournal(tmp_path / "state.sqlite3")
    await journal.create("task", OWNER, "codex", "session", "request")
    for index in range(510):
        await journal.append("task", OWNER, "reasoning", {"text": f"Summary {index}"})
    await journal.set_status("task", OWNER, "complete", output="Final")
    reopened = TaskJournal(journal.path)
    first = await reopened.read("task", OWNER)
    second = await reopened.read("task", OWNER, after=first["events"][-1]["id"])
    assert len(first["events"]) == 500
    assert first["events"] + second["events"] == [
        first["events"][0],
        *(
            {"text": f"Summary {index}", "id": index + 2, "type": "reasoning"}
            for index in range(510)
        ),
        {"id": 512, "type": "status"},
    ]
    assert first == await reopened.read("task", OWNER)
    assert await reopened.read("task", ("telegram", "2", "2")) is None
    with pytest.raises(TaskConflict):
        await reopened.append("task", OWNER, "reasoning", {"text": "late"})
    assert (await reopened.read("task", OWNER))["output"] == "Final"
