from __future__ import annotations

import asyncio
import sqlite3

import pytest

from agent_coder.tasks.journal import TaskConflict, TaskJournal

OWNER = ("telegram", "123", "123")


@pytest.mark.asyncio
async def test_journal_persists_ordered_events_and_output(tmp_path):
    journal = TaskJournal(tmp_path / "tasks.sqlite3")
    await journal.create("task-1", OWNER, "agent", "session-1", "request-1")
    await journal.append("task-1", OWNER, "assistant", {"text": "Изучаю проект"})
    await journal.append(
        "task-1",
        OWNER,
        "reasoning",
        {"text": "Нашёл проблему sk-12345678901234567890"},
    )
    await journal.update_output("task-1", OWNER, "Готовый ответ")

    result = await TaskJournal(tmp_path / "tasks.sqlite3").read(
        "task-1", OWNER, after=1
    )
    assert result is not None
    assert result["status"] == "running"
    assert result["output"] == "Готовый ответ"
    assert [event["id"] for event in result["events"]] == [2, 3]
    assert [event["type"] for event in result["events"]] == [
        "assistant",
        "reasoning",
    ]
    assert result["events"][1]["text"].endswith("<hidden>")


@pytest.mark.asyncio
async def test_journal_serializes_concurrent_writers(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    first = TaskJournal(path)
    second = TaskJournal(path)
    await first.create("task-1", OWNER, "codex", "session-1", "request-1")

    await asyncio.gather(
        *(
            (first if index % 2 else second).append(
                "task-1", OWNER, "assistant", {"text": str(index)}
            )
            for index in range(40)
        )
    )

    result = await first.read("task-1", OWNER)
    assert result is not None
    assert [event["id"] for event in result["events"]] == list(range(1, 42))


@pytest.mark.asyncio
async def test_journal_enforces_owner_isolation(tmp_path):
    journal = TaskJournal(tmp_path / "tasks.sqlite3")
    await journal.create("task-1", OWNER, "agent", "session-1", "request-1")

    assert await journal.read("task-1", ("telegram", "999", "999")) is None


@pytest.mark.asyncio
async def test_journal_terminal_transition_is_atomic(tmp_path):
    journal = TaskJournal(tmp_path / "tasks.sqlite3")
    await journal.create("task-1", OWNER, "agent", "session-1", "request-1")
    await journal.set_status(
        "task-1",
        OWNER,
        "complete",
        event_type="complete",
        payload={"summary": "Готово"},
    )

    result = await journal.read("task-1", OWNER)
    assert result is not None
    assert result["status"] == "complete"
    with pytest.raises(TaskConflict, match="terminal"):
        await journal.append("task-1", OWNER, "assistant", {"text": "late"})


@pytest.mark.asyncio
async def test_journal_rejects_reused_request_and_large_events(tmp_path):
    journal = TaskJournal(tmp_path / "tasks.sqlite3")
    await journal.create("task-1", OWNER, "agent", "session-1", "request-1")
    with pytest.raises(TaskConflict):
        await journal.create("task-2", OWNER, "agent", "session-1", "request-1")
    with pytest.raises(ValueError, match="too large"):
        await journal.append("task-1", OWNER, "assistant", {"text": "x" * (65 * 1024)})


def test_task_journal_schema_coexists_with_codex_schema(tmp_path):
    from agent_coder.codex.store import SCHEMA_VERSION, _migrate

    path = tmp_path / "state.sqlite3"
    journal = TaskJournal(path)
    db = journal._connect()
    db.close()

    db = sqlite3.connect(path)
    try:
        _migrate(db)
        names = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        assert {
            "codex_sessions",
            "codex_tasks",
            "app_tasks",
            "task_events",
            "task_journal_meta",
        } <= names
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        db.close()
