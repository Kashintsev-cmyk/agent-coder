"""Tests for shared public Codex task snapshots."""

import pytest

from agent_coder.codex.task_state import TaskRegistry


def start(registry, task_id="task-1", owner=1, profile="default"):
    return registry.start(
        owner, profile, "session-1", task_id, "request-1", "Test prompt"
    )


def test_owner_and_profile_isolation():
    registry = TaskRegistry()
    item = start(registry)

    assert registry.get(1, "task-1") is item
    assert registry.get(2, "task-1") is None
    assert registry.active(1, "default", "session-1") is item
    assert registry.active(2, "default", "session-1") is None
    assert registry.active(1, "other", "session-1") is None
    assert registry.active(1, "default", "other") is None


def test_duplicate_task_rejected():
    registry = TaskRegistry()
    item = start(registry)

    with pytest.raises(ValueError):
        start(registry)

    assert registry.get(1, "task-1") is item


def test_output_snapshot():
    item = start(TaskRegistry())

    item.update_output("Hello unfinished")
    assert item.output == "Hello "

    item.update_output("Hello completed ")
    assert item.output == "Hello completed "


def test_events_are_non_destructive():
    item = start(TaskRegistry())
    item.reasoning("First summary")
    item.reasoning("Second summary")

    first = item.read()
    second = item.read()

    assert first == second
    assert len(first["events"]) == 2
    assert item.read(1)["events"] == [first["events"][1]]
    assert item.read(2)["events"] == []

    first["events"][0]["text"] = "Modified"
    assert item.read()["events"][0]["text"] == "First summary"


def test_event_buffer_is_bounded():
    item = start(TaskRegistry())

    for i in range(100):
        item.reasoning(f"Summary {i}")

    events = item.read()["events"]

    assert len(events) == 32
    assert events[0]["id"] == 69
    assert events[-1]["id"] == 100


def test_finished_snapshot_is_immutable():
    registry = TaskRegistry()
    item = start(registry)

    item.reasoning("Summary")
    item.finish("completed", "Final answer")

    before = item.read()

    item.update_output("Unexpected output ")
    item.reasoning("Unexpected summary")
    item.finish("failed", "Unexpected result")

    assert item.read() == before
    assert item.finished
    assert item.status == "completed"
    assert item.output == "Final answer"
    assert registry.active(1, "default", "session-1") is None
    assert registry.get(1, "task-1") is item


def test_registry_evicts_finished_tasks_only():
    registry = TaskRegistry(limit=2)

    active = start(registry, "active")
    finished = start(registry, "finished")
    finished.finish("completed", "Done")

    newest = start(registry, "newest")

    assert registry.get(1, "active") is active
    assert registry.get(1, "finished") is None
    assert registry.get(1, "newest") is newest


def test_registry_never_evicts_active_tasks():
    registry = TaskRegistry(limit=1)
    item = start(registry)

    with pytest.raises(RuntimeError):
        start(registry, "other")

    assert registry.get(1, "task-1") is item


def test_secret_redaction(monkeypatch):
    secret = "private-test-secret-123456"
    monkeypatch.setenv("OPENAI_API_KEY", secret)

    registry = TaskRegistry()
    item = registry.start(1, "default", "session-1", "task-1", "request-1", secret)

    item.update_output(secret + " ")
    assert secret not in item.output

    item.reasoning(secret)
    item.finish("completed", secret)

    assert secret not in item.prompt
    assert secret not in repr(item.read())


def test_output_and_reasoning_are_bounded():
    item = start(TaskRegistry())
    item.reasoning("x" * 100000)
    item.finish("completed", "y" * 100000)

    assert len(item.events[0]["text"].encode()) < 12100
    assert len(item.output.encode()) < 48100


def test_registry_clear():
    registry = TaskRegistry()
    start(registry)

    registry.clear()

    assert registry.get(1, "task-1") is None
    assert registry.active(1, "default", "session-1") is None


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_registry_limit(limit):
    with pytest.raises(ValueError):
        TaskRegistry(limit=limit)
