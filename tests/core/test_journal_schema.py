"""Task journal schema 2 and the automatic migration from schema 1."""

import asyncio
import sqlite3

import pytest

from agent_coder.tasks.journal import JournalError, TaskConflict, TaskJournal

OWNER = ("telegram", "123", "123")
BEFORE, AFTER = "refs/agent-coder/t1-before", "refs/agent-coder/t1-after"

# Frozen copy of schema 1: do not derive it from the current code.
SCHEMA_1 = """
CREATE TABLE app_tasks (
    id TEXT PRIMARY KEY,
    owner_namespace TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    owner_scope_id TEXT NOT NULL,
    executor TEXT NOT NULL CHECK(executor IN ('agent','codex')),
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    executor_task_id TEXT,
    status TEXT NOT NULL CHECK(status IN (
        'queued','running','waiting_approval','complete',
        'error','cancelled','stopped','interrupted')),
    output TEXT NOT NULL DEFAULT '',
    sequence INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(
        owner_namespace,owner_user_id,owner_scope_id,
        executor,session_id,request_id
    )
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES app_tasks(id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(task_id,sequence)
);
CREATE TABLE task_journal_meta (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    version INTEGER NOT NULL
);
CREATE INDEX app_tasks_owner_session ON app_tasks(
    owner_namespace,owner_user_id,owner_scope_id,session_id,created_at
);
CREATE INDEX task_events_cursor ON task_events(task_id,sequence);
INSERT INTO task_journal_meta VALUES (1,1);
"""


def old_database(path):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA_1)
    for task_id, executor, status in (
        ("old-agent", "agent", "complete"),
        ("old-codex", "codex", "running"),
    ):
        db.execute(
            "INSERT INTO app_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, *OWNER, executor, "s", task_id, "exec", status,
             "answer", 2, "2026-01-01", "2026-01-02", None),
        )  # fmt: skip
        for sequence, kind, payload in (
            (1, "created", '{"prompt":"hi"}'),
            (2, "assistant", '{"text":"old"}'),
        ):
            db.execute(
                "INSERT INTO task_events(task_id,sequence,event_type,payload,"
                "created_at) VALUES (?,?,?,?,'2026-01-01')",
                (task_id, sequence, kind, payload),
            )
    db.commit()
    db.close()
    return path


def query(path, sql):
    db = sqlite3.connect(path)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def backups(path):
    return sorted(path.parent.glob(path.name + ".bak-*"))


VERSION = "SELECT version FROM task_journal_meta"


async def test_migration_keeps_old_records_and_makes_a_backup(tmp_path):
    path = old_database(tmp_path / "state.sqlite3")
    events = query(path, "SELECT * FROM task_events ORDER BY id")
    journal = TaskJournal(path)

    for task_id, executor, status in (
        ("old-agent", "agent", "complete"),
        ("old-codex", "codex", "running"),
    ):
        row = await journal.read(task_id, OWNER)
        assert (row["executor"], row["status"]) == (executor, status)
        assert (row["output"], row["executor_task_id"]) == ("answer", "exec")
        assert row["metadata"] == {"prompt": "hi"}
        assert row["events"][-1] == {"id": 2, "type": "assistant", "text": "old"}
        assert row["decision"] == "none"
        assert row["external_session_id"] is None
        assert row["snapshot_before"] is row["snapshot_after"] is None

    assert query(path, "SELECT * FROM task_events ORDER BY id") == events
    assert query(path, VERSION) == [(2,)]
    assert query(path, "PRAGMA foreign_key_check(task_events)") == []
    [backup] = backups(path)
    assert backup.stat().st_mode & 0o777 == 0o600
    assert query(backup, VERSION) == [(1,)]
    assert query(backup, "SELECT count(*) FROM app_tasks") == [(2,)]
    assert query(backup, "SELECT * FROM task_events ORDER BY id") == events
    assert not list(tmp_path.glob("*.partial"))

    # Old active rows continue to work, and links to events are still enforced.
    assert await journal.append("old-codex", OWNER, "assistant", {"text": "n"}) == 3
    db = journal._connect()
    try:
        db.execute("DELETE FROM app_tasks WHERE id='old-codex'")
    finally:
        db.close()
    assert query(path, "SELECT DISTINCT task_id FROM task_events") == [("old-agent",)]


async def test_repeated_and_concurrent_migration_is_harmless(tmp_path):
    path = old_database(tmp_path / "state.sqlite3")
    await asyncio.gather(
        *(TaskJournal(path).read("old-agent", OWNER) for _ in range(6))
    )
    await TaskJournal(path).create("new", OWNER, "claude", "s", "new")
    assert (await TaskJournal(path).read("new", OWNER))["executor"] == "claude"
    assert len(backups(path)) == 1
    assert query(path, "SELECT count(*) FROM app_tasks") == [(3,)]


async def test_failed_migration_leaves_the_old_database(tmp_path, monkeypatch):
    path = old_database(tmp_path / "state.sqlite3")
    migrate = TaskJournal._migrate_v1

    def broken(db):
        migrate(db)
        raise RuntimeError("boom")

    monkeypatch.setattr(TaskJournal, "_migrate_v1", staticmethod(broken))
    with pytest.raises(RuntimeError, match="boom"):
        await TaskJournal(path).read("old-agent", OWNER)
    assert query(path, VERSION) == [(1,)]
    assert query(path, "SELECT count(*) FROM task_events") == [(4,)]
    monkeypatch.undo()
    assert await TaskJournal(path).read("old-agent", OWNER) is not None


async def test_no_migration_without_backup(tmp_path, monkeypatch):
    path = old_database(tmp_path / "state.sqlite3")

    def no_space(self):
        raise OSError("disk full")

    monkeypatch.setattr(TaskJournal, "_backup", no_space)
    with pytest.raises(OSError):
        await TaskJournal(path).read("old-agent", OWNER)
    assert query(path, VERSION) == [(1,)]


async def test_fresh_database_needs_no_backup(tmp_path):
    path = tmp_path / "state.sqlite3"
    await TaskJournal(path).create("t1", OWNER, "claude", "s", "r")
    assert query(path, VERSION) == [(2,)]
    assert backups(path) == []


async def test_newer_schema_is_refused_untouched(tmp_path):
    path = old_database(tmp_path / "state.sqlite3")
    db = sqlite3.connect(path)
    db.execute("UPDATE task_journal_meta SET version=3")
    db.commit()
    db.close()
    with pytest.raises(JournalError, match="Unsupported"):
        await TaskJournal(path).read("old-agent", OWNER)
    assert query(path, VERSION) == [(3,)]
    assert backups(path) == []


async def test_new_fields_are_written_and_survive_reopen(tmp_path):
    path = old_database(tmp_path / "state.sqlite3")
    journal = TaskJournal(path)
    await journal.create("t1", OWNER, "claude", "s", "r")
    await journal.set_external_session("t1", OWNER, "ext-1")
    await journal.set_snapshot("t1", OWNER, before=BEFORE)
    with pytest.raises(TaskConflict):
        await journal.set_decision("t1", OWNER, "committed")  # still running
    await journal.set_status("t1", OWNER, "complete")
    await journal.set_snapshot("t1", OWNER, after=AFTER)
    await journal.set_decision("t1", OWNER, "rolled_back")
    await journal.set_decision("t1", OWNER, "rolled_back")

    row = await TaskJournal(path).read("t1", OWNER)
    assert row["external_session_id"] == "ext-1"
    assert (row["snapshot_before"], row["snapshot_after"]) == (BEFORE, AFTER)
    assert row["decision"] == "rolled_back"

    with pytest.raises(TaskConflict):
        await journal.set_decision("t1", OWNER, "committed")
    with pytest.raises(TaskConflict):
        await journal.set_snapshot("t1", OWNER, before=AFTER)
    with pytest.raises(TaskConflict):
        await journal.set_external_session("t1", OWNER, "ext-2")
    with pytest.raises(ValueError):
        await journal.set_snapshot("t1", OWNER, before="refs/heads/main")
    with pytest.raises(ValueError):
        await journal.set_decision("t1", OWNER, "none")


async def test_foreign_owner_cannot_update(tmp_path):
    journal = TaskJournal(tmp_path / "state.sqlite3")
    await journal.create("t1", OWNER, "claude", "s", "r")
    foreign = ("telegram", "9", "9")
    with pytest.raises(TaskConflict):
        await journal.set_external_session("t1", foreign, "x")
    with pytest.raises(TaskConflict):
        await journal.set_snapshot("t1", foreign, before=BEFORE)


async def test_restart_marks_claude_tasks_interrupted(tmp_path):
    journal = TaskJournal(tmp_path / "state.sqlite3")
    await journal.create("t1", OWNER, "claude", "s", "r")
    await journal.set_external_session("t1", OWNER, "ext-1")
    assert await journal.interrupt_active(OWNER, "claude") == 1
    row = await journal.read("t1", OWNER)
    assert row["status"] == "interrupted"
    assert (row["external_session_id"], row["decision"]) == ("ext-1", "none")
