"""Integration tests using isolated SQLite files and independent connections."""

import asyncio
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing

import pytest

from agent_coder.codex import store as module
from agent_coder.codex.errors import (
    Conflict,
    InvalidTransition,
    NotFound,
    SchemaError,
    StoreError,
)
from agent_coder.codex.models import (
    ErrorCode,
    OwnerRef,
)
from agent_coder.codex.models import (
    SessionStatus as S,
)
from agent_coder.codex.models import (
    TaskStatus as T,
)
from agent_coder.codex.store import SCHEMA_VERSION, SessionStore

OWNER = OwnerRef("cli", "user", "local")


@pytest.fixture
def path(tmp_path):
    return tmp_path / "codex" / "state.sqlite3"


@pytest.fixture
async def store(path):
    async with SessionStore(path) as db:
        yield db


async def create(db, path, owner=OWNER):
    return await db.create_session(owner, path.parent, workspace_key="project")


async def starting(db, s):
    task = await db.create_task(OWNER, s.id, request_id="r")
    return await db.transition_task(
        OWNER,
        task.id,
        T.STARTING,
        revision=task.revision,
        manager_instance_id="manager",
    )


async def test_roundtrip_and_replay(path):
    async with SessionStore(path) as db:
        s = await create(db, path)
        assert s.thread_id is None and s.status == S.READY
        t = await starting(db, s)
        assert t.started_at and t.manager_instance_id == "manager"
        t = await db.bind_thread(OWNER, t.id, "thread", revision=t.revision)
        assert await db.bind_thread(OWNER, t.id, "thread", revision=t.revision) == t
        t = await db.transition_task(
            OWNER, t.id, T.RUNNING, revision=t.revision, turn_id="turn"
        )
        for status in (T.FINALIZING, T.COMPLETED):
            t = await db.transition_task(OWNER, t.id, status, revision=t.revision)
        assert t.finished_at and t.turn_id == "turn"
    async with SessionStore(path) as db:
        saved = await db.get_session(OWNER, s.id)
        assert saved.thread_id == "thread" and saved.last_task_id == t.id
        assert saved.workspace == path.parent and saved.created_at == s.created_at
        assert await db.get_task(OWNER, t.id) == t
        new = await db.create_task(OWNER, s.id, request_id="next")
        assert new.thread_id == "thread" and new.turn_id is None
        assert await db.create_task(OWNER, s.id, request_id="r") == t
        assert (await db.get_session(OWNER, s.id)).last_task_id == new.id
    assert path.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert not raw.execute("PRAGMA foreign_key_check").fetchall()
        assert raw.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize(
    "other",
    [
        OwnerRef("web", "user", "local"),
        OwnerRef("cli", "other", "local"),
        OwnerRef("cli", "user", "remote"),
    ],
)
async def test_owner_isolation(store, path, other):
    s = await create(store, path)
    t = await starting(store, s)
    assert await store.list_sessions(other) == []
    for operation in (
        store.get_session(other, s.id),
        store.get_task(other, t.id),
        store.create_task(other, s.id, request_id="r"),
        store.bind_thread(other, t.id, "tid", revision=t.revision),
        store.transition_task(other, t.id, T.UNKNOWN, revision=t.revision),
        store.transition_session(other, s.id, S.ARCHIVED, revision=1),
    ):
        with pytest.raises(NotFound):
            await operation
    assert await store.get_task(OWNER, t.id) == t


async def test_conflicting_bindings_and_invalid_metadata(store, path):
    a = await starting(store, await create(store, path))
    b = await starting(store, await create(store, path))
    a = await store.bind_thread(OWNER, a.id, "thread", revision=a.revision)
    for task, thread in ((a, "other"), (b, "thread")):
        with pytest.raises(Conflict):
            await store.bind_thread(OWNER, task.id, thread, revision=task.revision)
    assert (await store.get_session(OWNER, b.session_id)).thread_id is None
    with pytest.raises(Conflict):
        await store.bind_thread(OWNER, b.id, "tid", revision=0)
    for status, kwargs in [
        (T.RUNNING, {"turn_id": "turn"}),
        (T.FAILED, {"turn_id": "turn"}),
        (T.UNKNOWN, {"manager_instance_id": "x"}),
        (T.FAILED, {"error_code": "private details"}),
        (T.COMPLETED, {}),
    ]:
        with pytest.raises(InvalidTransition):
            await store.transition_task(
                OWNER, b.id, status, revision=b.revision, **kwargs
            )
    assert await store.get_task(OWNER, b.id) == b
    assert b"private details" not in path.read_bytes()


async def test_review_and_archive(store, path):
    s = await create(store, path)
    t = await starting(store, s)
    for revision in (0, 1):
        with pytest.raises(Conflict):
            await store.transition_session(OWNER, s.id, S.ARCHIVED, revision=revision)
    updated = await store.transition_task(
        OWNER, t.id, T.UNKNOWN, revision=t.revision, error_code=ErrorCode.PROCESS
    )
    assert updated.error_code == ErrorCode.PROCESS
    s = await store.get_session(OWNER, s.id)
    assert s.status == S.NEEDS_REVIEW
    with pytest.raises(Conflict):
        await store.create_task(OWNER, s.id, request_id="next")
    s = await store.transition_session(OWNER, s.id, S.READY, revision=s.revision)
    s = await store.transition_session(OWNER, s.id, S.ARCHIVED, revision=s.revision)
    with pytest.raises(Conflict):
        await store.create_task(OWNER, s.id, request_id="next")
    with pytest.raises(InvalidTransition):
        await store.transition_session(OWNER, s.id, S.READY, revision=s.revision)


async def test_concurrent_initialization_and_retries(path):
    async with SessionStore(path) as db:
        s = await create(db, path)

    async def submit():
        async with SessionStore(path) as conn:
            return await conn.create_task(OWNER, s.id, request_id="same")

    results = await asyncio.gather(*(submit() for _ in range(12)))
    assert len(set(results)) == 1
    async with SessionStore(path) as db:
        assert (await db.get_session(OWNER, s.id)).revision == 1


async def test_racing_writes_and_stale_revision(store, path):
    s = await create(store, path)
    async with SessionStore(path) as other:
        results = await asyncio.gather(
            store.create_task(OWNER, s.id, request_id="first"),
            other.create_task(OWNER, s.id, request_id="second"),
            return_exceptions=True,
        )
        assert sum(isinstance(x, Conflict) for x in results) == 1
        tid = (await store.get_session(OWNER, s.id)).last_task_id
        results = await asyncio.gather(
            store.transition_task(OWNER, tid, T.STARTING, revision=0),
            other.transition_task(OWNER, tid, T.CANCELLED, revision=0),
            return_exceptions=True,
        )
        assert sum(isinstance(x, Conflict) for x in results) == 1
        assert (await other.get_task(OWNER, tid)).revision == 1


async def test_rollback_between_insert_and_update(store, path):
    s = await create(store, path)
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON codex_sessions
            BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
        with pytest.raises(Conflict):
            await store.create_task(OWNER, s.id, request_id="a")
        assert raw.execute("SELECT COUNT(*) FROM codex_tasks").fetchone() == (0,)
        assert await store.get_session(OWNER, s.id) == s
        raw.execute("DROP TRIGGER fail_update")
    assert (await store.create_task(OWNER, s.id, request_id="a")).revision == 0


async def test_cancel_during_transaction(store, path, monkeypatch):
    s = await create(store, path)
    reached = threading.Event()
    release = threading.Event()
    original = module._get_task

    def pause(*args):
        reached.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(module, "_get_task", pause)
    future = asyncio.create_task(store.create_task(OWNER, s.id, request_id="r"))
    try:
        assert await asyncio.to_thread(reached.wait, 3)
        future.cancel()
        with pytest.raises(asyncio.CancelledError):
            await future
    finally:
        release.set()
    assert await store.get_session(OWNER, s.id) == s
    assert (await store.create_task(OWNER, s.id, request_id="r")).revision == 0


async def test_crashed_writer(path):
    async with SessionStore(path) as db:
        s = await create(db, path)
    # Force dirty pages out of SQLite's cache and exit without rollback.
    script = """
import os, sqlite3, sys
db=sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE codex_sessions SET status='archived'")
db.execute("CREATE TABLE partial(data BLOB)")
db.execute("INSERT INTO partial VALUES (zeroblob(131072))")
os._exit(47)
"""
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-I", "-c", script, str(path)]
    )
    assert result.returncode == 47
    async with SessionStore(path) as db:
        assert await db.list_sessions(OWNER) == [s]
    with closing(sqlite3.connect(path)) as raw:
        assert (
            raw.execute(
                "SELECT name FROM sqlite_master WHERE name='partial'"
            ).fetchone()
            is None
        )
        assert raw.execute("PRAGMA integrity_check").fetchone() == ("ok",)


async def test_migrations_fail_atomically(path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(
            module,
            "_MIGRATIONS",
            (("CREATE TABLE partial(id INTEGER)", "INVALID SQL"),),
        )
        with pytest.raises(StoreError):
            async with SessionStore(path):
                pytest.fail()
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone() == (0,)
        assert not raw.execute("SELECT name FROM sqlite_master").fetchall()
        raw.execute("PRAGMA user_version=999")
    with pytest.raises(SchemaError):
        async with SessionStore(path):
            pytest.fail()


async def test_context_lifecycle(path):
    db = SessionStore(path)
    with pytest.raises(StoreError):
        await db.list_sessions(OWNER)
    async with db:
        with pytest.raises(ValueError):
            await db.create_session(OWNER, path, workspace_key="file")
    with pytest.raises(StoreError):
        async with db:
            pytest.fail()


@pytest.mark.parametrize("version", [0, SCHEMA_VERSION])
async def test_reject_unrelated_database(path, version):
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE unrelated(id INTEGER)")
        db.execute(f"PRAGMA user_version={version}")
    with pytest.raises(SchemaError):
        async with SessionStore(path):
            pytest.fail()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [
            ("unrelated",)
        ]


async def test_independent_writer_processes(store, path):
    session = await create(store, path)
    # A barrier ensures both writers have their own connection before submitting.
    script = """
import asyncio, sys
from pathlib import Path
from agent_coder.codex.models import OwnerRef
from agent_coder.codex.store import SessionStore

async def main():
    async with SessionStore(Path(sys.argv[1])) as db:
        print("ready",flush=True)
        input()
        task = await db.create_task(OwnerRef("cli","user","local"),sys.argv[2],request_id="retry")
        print(task.id)

asyncio.run(main())
"""
    processes = []
    try:
        async with asyncio.timeout(15):
            for _ in range(2):
                processes.append(
                    await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-B",
                        "-c",
                        script,
                        str(path),
                        session.id,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                    )
                )
            for proc in processes:
                assert proc.stdout is not None
                assert await proc.stdout.readline() == b"ready\n"
            outputs = await asyncio.gather(*(p.communicate(b"go\n") for p in processes))
            assert all(p.returncode == 0 for p in processes)
            saved = await store.get_session(OWNER, session.id)
            assert saved.revision == 1
            assert [out.strip().decode() for out, _ in outputs] == [
                saved.last_task_id
            ] * 2
    finally:
        for proc in processes:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


async def test_profile_isolation_and_immutability(store, path):
    with pytest.raises(ValueError):
        await store.create_session(
            OWNER, path.parent, workspace_key="project", profile_id=" "
        )
    for profile in ("default", "work"):
        session = await store.create_session(
            OWNER, path.parent, workspace_key="project", profile_id=profile
        )
        assert session.owner == OWNER and session.profile_id == profile
        task = await starting(store, session)
        task = await store.bind_thread(
            OWNER, task.id, "shared-thread", revision=task.revision
        )
        await store.transition_task(
            OWNER, task.id, T.RUNNING, revision=task.revision, turn_id="shared-turn"
        )
        with closing(sqlite3.connect(path)) as raw:
            raw.execute("PRAGMA foreign_keys=ON")
            with pytest.raises(sqlite3.IntegrityError, match="Immutable"):
                raw.execute(
                    "UPDATE codex_sessions SET profile_id='new' WHERE id=?",
                    (session.id,),
                )
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                raw.execute(
                    "UPDATE codex_tasks SET profile_id='new' WHERE id=?", (task.id,)
                )
    async with SessionStore(path) as reopened:
        sessions = await reopened.list_sessions(OWNER)
        assert {s.profile_id for s in sessions} == {"work", "default"}
        assert all(s.thread_id == "shared-thread" for s in sessions)
        assert len({s.last_task_id for s in sessions}) == 2


async def test_turn_unique_within_profile(store, path):
    for index in range(2):
        session = await create(store, path)
        assert session.profile_id == "default"
        t = await starting(store, session)
        t = await store.bind_thread(OWNER, t.id, f"thread-{index}", revision=t.revision)
        if index == 0:
            await store.transition_task(
                OWNER, t.id, T.RUNNING, revision=t.revision, turn_id="same"
            )
        else:
            with pytest.raises(Conflict):
                await store.transition_task(
                    OWNER, t.id, T.RUNNING, revision=t.revision, turn_id="same"
                )
            assert await store.get_task(OWNER, t.id) == t


async def test_migrate_populated_v1(path):
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for statement in module._MIGRATIONS[0]:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
        now = "2026-01-01T00:00:00+00:00"
        db.execute(
            """INSERT INTO codex_sessions VALUES
            ('s','cli','user','local','/tmp','project','thread','ready',?,?,NULL,2)""",
            (now, now),
        )
        db.execute(
            """INSERT INTO codex_tasks VALUES
            ('t','s','r','completed','thread','turn','manager',?,?,?,NULL,4)""",
            (now, now, now),
        )
        db.execute("UPDATE codex_sessions SET last_task_id='t'")
    async with SessionStore(path) as db2:
        s = await db2.get_session(OWNER, "s")
        assert (s.profile_id, s.thread_id, s.last_task_id, s.revision) == (
            "default",
            "thread",
            "t",
            2,
        )
        t = await db2.create_task(OWNER, "s", request_id="r")
        assert (t.id, t.turn_id, t.status, t.revision) == ("t", "turn", T.COMPLETED, 4)
        assert (
            await db2.create_task(OWNER, "s", request_id="next")
        ).thread_id == "thread"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
