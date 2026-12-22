"""Shared durable task status and public event journal."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from agent_coder.log_safety import public_text

_ACTIVE = ("queued", "running", "waiting_approval")
_TERMINAL = ("complete", "error", "cancelled", "stopped", "interrupted")
_STATUSES = (*_ACTIVE, *_TERMINAL)
_EXECUTORS = ("agent", "codex", "claude")
_DECISIONS = ("committed", "rolled_back")
_SCHEMA_VERSION = 2
_SNAPSHOT_REF = re.compile(r"refs/agent-coder/[A-Za-z0-9_-]{1,64}")
_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAX_EVENT_BYTES = 64 * 1024
_MAX_OUTPUT_CHARS = 1024 * 1024

# Schema 2 columns of app_tasks that schema 1 also had, in the same order.
_V1_COLUMNS = (
    "id,owner_namespace,owner_user_id,owner_scope_id,executor,session_id,"
    "request_id,executor_task_id,status,output,sequence,created_at,updated_at,"
    "finished_at"
)
_TASKS_TABLE = """
CREATE TABLE IF NOT EXISTS {name} (
    id TEXT PRIMARY KEY,
    owner_namespace TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    owner_scope_id TEXT NOT NULL,
    executor TEXT NOT NULL CHECK(executor IN ('agent','codex','claude')),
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
    external_session_id TEXT,
    snapshot_before TEXT,
    snapshot_after TEXT,
    decision TEXT NOT NULL DEFAULT 'none'
        CHECK(decision IN ('none','committed','rolled_back')),
    UNIQUE(
        owner_namespace,owner_user_id,owner_scope_id,
        executor,session_id,request_id
    )
)
"""
_SCHEMA = (
    _TASKS_TABLE.format(name="app_tasks"),
    """CREATE TABLE IF NOT EXISTS task_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES app_tasks(id) ON DELETE CASCADE,
        sequence INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(task_id,sequence)
    )""",
    """CREATE TABLE IF NOT EXISTS task_journal_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        version INTEGER NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS app_tasks_owner_session ON app_tasks(
        owner_namespace,owner_user_id,owner_scope_id,session_id,created_at
    )""",
    "CREATE INDEX IF NOT EXISTS task_events_cursor ON task_events(task_id,sequence)",
)


class JournalError(RuntimeError):
    """Base error for task journal operations."""


class TaskNotFound(JournalError):
    """Task is not visible to the supplied owner."""


class TaskConflict(JournalError):
    """Task identity or lifecycle conflicts with the operation."""


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return public_text(value, _MAX_EVENT_BYTES)
    if isinstance(value, list):
        return [_redact(item) for item in value[:100]]
    if isinstance(value, dict):
        return {
            public_text(str(key), 128): _redact(item)
            for key, item in list(value.items())[:100]
            if isinstance(key, (str, int))
        }
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:1000]


class TaskJournal:
    """SQLite SSOT for application task lifecycle and ordered public events.

    Codex keeps its executor-specific session/turn metadata in the same
    database. Telegram and Web share this journal across processes.
    """

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            from agent_coder.config import config

            path = config.SESSIONS_DIR.resolve() / "codex" / "state.sqlite3"
        self.path = path
        self._lock = Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        existed = self.path.exists()
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        if not existed:
            os.chmod(self.path, 0o600)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        if self._ready:
            return db
        try:
            with self._lock:
                if not self._ready:
                    self._prepare(db)
                    self._ready = True
        except BaseException:
            db.close()
            raise
        return db

    def _prepare(self, db: sqlite3.Connection) -> None:
        """Create the schema or migrate it, all in one write transaction."""
        # Dropping the old table must not cascade into task_events. The pragma
        # is ignored inside a transaction, so it is switched around it.
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            meta = None
            if "task_journal_meta" in tables:
                meta = db.execute(
                    "SELECT version FROM task_journal_meta WHERE singleton=1"
                ).fetchone()
            version = meta[0] if meta else 1 if "app_tasks" in tables else None
            if version not in (None, 1, _SCHEMA_VERSION):
                raise JournalError("Unsupported task journal schema")
            if version == 1 and "app_tasks" in tables:
                self._backup()
                self._migrate_v1(db)
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(
                """INSERT INTO task_journal_meta VALUES (1,?)
                ON CONFLICT(singleton) DO UPDATE SET version=excluded.version""",
                (_SCHEMA_VERSION,),
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        db.execute("PRAGMA foreign_keys=ON")

    def _backup(self) -> Path:
        """Copy the database next to itself while writers are locked out."""
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        target = self.path.with_name(f"{self.path.name}.bak-{stamp}")
        partial = target.with_name(target.name + ".partial")
        os.close(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with (
                closing(sqlite3.connect(self.path, timeout=5)) as source,
                closing(sqlite3.connect(partial)) as copy,
            ):
                source.backup(copy)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
        return target

    @staticmethod
    def _migrate_v1(db: sqlite3.Connection) -> None:
        """Rebuild app_tasks: SQLite cannot widen the executor CHECK in place."""
        db.execute(_TASKS_TABLE.format(name="app_tasks_v2"))
        db.execute(
            f"INSERT INTO app_tasks_v2 ({_V1_COLUMNS}) "  # nosec B608 - constants
            f"SELECT {_V1_COLUMNS} FROM app_tasks"
        )
        db.execute("DROP TABLE app_tasks")
        db.execute("ALTER TABLE app_tasks_v2 RENAME TO app_tasks")
        if db.execute("PRAGMA foreign_key_check(task_events)").fetchone():
            raise JournalError("Task journal migration broke event links")

    @staticmethod
    def _owner(owner: tuple[str, str, str]) -> tuple[str, str, str]:
        if (
            not isinstance(owner, tuple)
            or len(owner) != 3
            or any(
                not isinstance(part, str) or not part or len(part) > 256
                for part in owner
            )
        ):
            raise ValueError("Invalid task owner")
        return owner

    async def create(
        self,
        task_id: str,
        owner: tuple[str, str, str],
        executor: str,
        session_id: str,
        request_id: str,
        *,
        executor_task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        owner = self._owner(owner)
        if (
            not task_id
            or len(task_id) > 256
            or executor not in _EXECUTORS
            or not session_id
            or len(session_id) > 512
            or not request_id
            or len(request_id) > 256
        ):
            raise ValueError("Invalid task")
        created_payload = _redact(metadata or {})
        if not isinstance(created_payload, dict):
            raise ValueError("Invalid task metadata")
        created_payload["executor"] = executor
        encoded = json.dumps(created_payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > _MAX_EVENT_BYTES:
            raise ValueError("Task metadata is too large")

        await asyncio.to_thread(
            self._create,
            task_id,
            owner,
            executor,
            session_id,
            request_id,
            executor_task_id,
            encoded,
        )

    def _create(
        self,
        task_id,
        owner,
        executor,
        session_id,
        request_id,
        executor_task_id,
        encoded,
    ):
        now = _now()
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO app_tasks
                (id,owner_namespace,owner_user_id,owner_scope_id,executor,
                 session_id,request_id,executor_task_id,status,sequence,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?, 'running',1,?,?)""",
                (
                    task_id,
                    *owner,
                    executor,
                    session_id,
                    request_id,
                    executor_task_id,
                    now,
                    now,
                ),
            )
            db.execute(
                """INSERT INTO task_events
                (task_id,sequence,event_type,payload,created_at)
                VALUES (?,1,'created',?,?)""",
                (task_id, encoded, now),
            )
            db.commit()
        except sqlite3.IntegrityError as exc:
            db.rollback()
            raise TaskConflict("Task or request already exists") from exc
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    async def bind_executor_task(
        self, task_id: str, owner: tuple[str, str, str], executor_task_id: str
    ) -> None:
        """Bind an admitted executor handle to an already published task."""
        owner = self._owner(owner)
        if not executor_task_id or len(executor_task_id) > 256:
            raise ValueError("Invalid executor task")
        await asyncio.to_thread(
            self._bind_executor_task, task_id, owner, executor_task_id
        )

    def _bind_executor_task(self, task_id, owner, executor_task_id):
        db = self._connect()
        try:
            with db:
                result = db.execute(
                    """UPDATE app_tasks SET executor_task_id=?,updated_at=?
                    WHERE id=? AND owner_namespace=? AND owner_user_id=?
                    AND owner_scope_id=? AND status IN ('queued','running','waiting_approval')
                    AND (executor_task_id IS NULL OR executor_task_id=?)""",
                    (executor_task_id, _now(), task_id, *owner, executor_task_id),
                )
                if result.rowcount != 1:
                    raise TaskConflict("Task cannot be bound")
        finally:
            db.close()

    async def set_external_session(
        self, task_id: str, owner: tuple[str, str, str], external_session_id: str
    ) -> None:
        """Remember the agent CLI's own session id, needed to resume it."""
        owner = self._owner(owner)
        if not external_session_id or len(external_session_id) > 512:
            raise ValueError("Invalid external session")
        await asyncio.to_thread(
            self._update_task,
            """UPDATE app_tasks SET external_session_id=?,updated_at=?
            WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?
            AND status IN ('queued','running','waiting_approval')""",
            (external_session_id, _now(), task_id, *owner),
        )

    async def set_snapshot(
        self,
        task_id: str,
        owner: tuple[str, str, str],
        *,
        before: str | None = None,
        after: str | None = None,
    ) -> None:
        """Record snapshot refs. A recorded ref is never replaced."""
        owner = self._owner(owner)
        refs = [ref for ref in (before, after) if ref is not None]
        if not refs or not all(_SNAPSHOT_REF.fullmatch(ref) for ref in refs):
            raise ValueError("Invalid snapshot ref")
        await asyncio.to_thread(
            self._update_task,
            """UPDATE app_tasks SET
            snapshot_before=coalesce(snapshot_before,?),
            snapshot_after=coalesce(snapshot_after,?),updated_at=?
            WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?
            AND coalesce(snapshot_before=?,1) AND coalesce(snapshot_after=?,1)""",
            (before, after, _now(), task_id, *owner, before, after),
        )

    async def set_decision(
        self, task_id: str, owner: tuple[str, str, str], decision: str
    ) -> None:
        """Record the user's choice for a finished task; it cannot be changed."""
        owner = self._owner(owner)
        if decision not in _DECISIONS:
            raise ValueError("Invalid task decision")
        await asyncio.to_thread(
            self._update_task,
            """UPDATE app_tasks SET decision=?,updated_at=?
            WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?
            AND status IN ('complete','error','cancelled','stopped','interrupted')
            AND decision IN ('none',?)""",
            (decision, _now(), task_id, *owner, decision),
        )

    def _update_task(self, sql: str, params: tuple[Any, ...]) -> None:
        db = self._connect()
        try:
            if db.execute(sql, params).rowcount != 1:
                raise TaskConflict("Task cannot be updated")
        finally:
            db.close()

    async def append(
        self,
        task_id: str,
        owner: tuple[str, str, str],
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> int:
        owner = self._owner(owner)
        if not isinstance(event_type, str) or not _EVENT_TYPE.fullmatch(event_type):
            raise ValueError("Invalid event type")
        clean = _redact(payload or {})
        if not isinstance(clean, dict):
            raise ValueError("Event payload must be an object")
        encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > _MAX_EVENT_BYTES:
            raise ValueError("Task event is too large")
        return await asyncio.to_thread(
            self._append, task_id, owner, event_type, encoded
        )

    def _append(self, task_id, owner, event_type, encoded):
        now = _now()
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT sequence,status FROM app_tasks
                WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?""",
                (task_id, *owner),
            ).fetchone()
            if row is None:
                raise TaskNotFound("Task not found")
            if row["status"] not in _ACTIVE:
                raise TaskConflict("Task is already terminal")
            sequence = row["sequence"] + 1
            db.execute(
                "UPDATE app_tasks SET sequence=?,updated_at=? WHERE id=?",
                (sequence, now, task_id),
            )
            db.execute(
                """INSERT INTO task_events
                (task_id,sequence,event_type,payload,created_at) VALUES (?,?,?,?,?)""",
                (task_id, sequence, event_type, encoded, now),
            )
            db.commit()
            return sequence
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    async def update_output(
        self, task_id: str, owner: tuple[str, str, str], output: str
    ) -> None:
        owner = self._owner(owner)
        if not isinstance(output, str):
            raise ValueError("Invalid task output")
        await asyncio.to_thread(
            self._update_output,
            task_id,
            owner,
            public_text(output, _MAX_OUTPUT_CHARS),
        )

    def _update_output(self, task_id, owner, output):
        db = self._connect()
        try:
            cur = db.execute(
                """UPDATE app_tasks SET output=?,updated_at=?
                WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?
                AND status IN ('queued','running','waiting_approval')""",
                (output, _now(), task_id, *owner),
            )
            if cur.rowcount != 1:
                raise TaskNotFound("Active task not found")
        finally:
            db.close()

    async def set_status(
        self,
        task_id: str,
        owner: tuple[str, str, str],
        status: str,
        *,
        event_type: str = "status",
        payload: dict[str, Any] | None = None,
        output: str | None = None,
    ) -> None:
        owner = self._owner(owner)
        if status not in _STATUSES or not _EVENT_TYPE.fullmatch(event_type):
            raise ValueError("Invalid task status")
        clean = _redact(payload or {})
        encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > _MAX_EVENT_BYTES:
            raise ValueError("Task event is too large")
        if output is not None:
            if not isinstance(output, str):
                raise ValueError("Invalid task output")
            output = public_text(output, _MAX_OUTPUT_CHARS)

        await asyncio.to_thread(
            self._set_status,
            task_id,
            owner,
            status,
            event_type,
            encoded,
            output,
        )

    def _set_status(self, task_id, owner, status, event_type, encoded, output):
        now = _now()
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT sequence,status FROM app_tasks
                WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?""",
                (task_id, *owner),
            ).fetchone()
            if row is None:
                raise TaskNotFound("Task not found")
            current = row["status"]
            allowed = {
                "queued": {"running", "error", "cancelled", "interrupted"},
                "running": set(_TERMINAL) | {"waiting_approval"},
                "waiting_approval": set(_TERMINAL) | {"running"},
            }
            if current not in _ACTIVE or (
                status != current and status not in allowed[current]
            ):
                raise TaskConflict("Invalid task status transition")
            sequence = row["sequence"] + 1
            finished = now if status in _TERMINAL else None
            db.execute(
                """UPDATE app_tasks SET status=?,sequence=?,updated_at=?,
                finished_at=coalesce(?,finished_at),
                output=coalesce(?,output) WHERE id=?""",
                (status, sequence, now, finished, output, task_id),
            )
            db.execute(
                """INSERT INTO task_events
                (task_id,sequence,event_type,payload,created_at) VALUES (?,?,?,?,?)""",
                (task_id, sequence, event_type, encoded, now),
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    async def read(
        self, task_id: str, owner: tuple[str, str, str], *, after: int = 0
    ) -> dict[str, Any] | None:
        owner = self._owner(owner)
        if type(after) is not int or after < 0:
            raise ValueError("Invalid event cursor")
        return await asyncio.to_thread(self._read, task_id, owner, after)

    def _read(self, task_id, owner, after):
        db = self._connect()
        try:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT id,executor,session_id,executor_task_id,request_id,
                status,output,sequence,external_session_id,snapshot_before,
                snapshot_after,decision FROM app_tasks
                WHERE id=? AND owner_namespace=? AND owner_user_id=? AND owner_scope_id=?""",
                (task_id, *owner),
            ).fetchone()
            if row is None:
                return None
            created = db.execute(
                """SELECT payload FROM task_events
                WHERE task_id=? AND sequence=1""",
                (task_id,),
            ).fetchone()

            events = db.execute(
                """SELECT sequence,event_type,payload FROM task_events
                WHERE task_id=? AND sequence>? ORDER BY sequence LIMIT 500""",
                (task_id, after),
            ).fetchall()
            return {
                "task_id": row["id"],
                "executor": row["executor"],
                "session_id": row["session_id"],
                "executor_task_id": row["executor_task_id"],
                "request_id": row["request_id"],
                "metadata": json.loads(created["payload"]) if created else {},
                "sequence": row["sequence"],
                "status": row["status"],
                "output": row["output"],
                "external_session_id": row["external_session_id"],
                "snapshot_before": row["snapshot_before"],
                "snapshot_after": row["snapshot_after"],
                "decision": row["decision"],
                "pending_approvals": [],
                "events": [
                    {
                        **json.loads(event["payload"]),
                        "id": event["sequence"],
                        "type": event["event_type"],
                    }
                    for event in events
                ],
            }
        finally:
            db.close()

    def agent_session_lock(self, owner: tuple[str, str, str], session_id: str) -> int:
        """Nonblocking process lease; callers must close the fd, never unlink it."""
        owner = self._owner(owner)
        digest = hashlib.sha256(json.dumps([*owner, session_id]).encode()).hexdigest()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = self.path.parent / "agent-task-locks"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(directory / digest, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise TaskConflict("Agent session already active") from exc
        except BaseException:
            os.close(fd)
            raise
        return fd

    async def agent_active(self, owner: tuple[str, str, str], session_id: str):
        """Reconcile stale Agent rows only when the session lease is available."""
        active = await self.active_for_session(owner, session_id, executor="agent")
        if active is None:
            return None
        try:
            fd = self.agent_session_lock(owner, session_id)
        except TaskConflict:
            return active
        try:
            await self.interrupt_active(owner, "agent", session_id=session_id)
            return None
        finally:
            os.close(fd)

    async def interrupt_active(
        self,
        owner: tuple[str, str, str],
        executor: str,
        *,
        session_id: str | None = None,
    ) -> int:
        """Recover orphaned tasks while holding the executor's exclusive process lock."""
        owner = self._owner(owner)
        if executor not in _EXECUTORS:
            raise ValueError("Invalid executor")
        if executor == "agent" and session_id is None:
            raise ValueError("Agent recovery requires a session lease")
        # Keep the caller's lease until the database transaction really finishes.
        work = asyncio.create_task(
            asyncio.to_thread(self._interrupt_active, owner, executor, session_id)
        )
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            while not work.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(work)
            work.result()
            raise

    def _interrupt_active(self, owner, executor, session_id):
        now = _now()
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT id,sequence FROM app_tasks
                WHERE owner_namespace=? AND owner_user_id=? AND owner_scope_id=?
                AND executor=? AND status IN ('queued','running','waiting_approval')
                AND (? IS NULL OR session_id=?)""",
                (*owner, executor, session_id, session_id),
            ).fetchall()
            for row in rows:
                sequence = row["sequence"] + 1
                db.execute(
                    """UPDATE app_tasks SET status='interrupted',sequence=?,
                    updated_at=?,finished_at=? WHERE id=?""",
                    (sequence, now, now, row["id"]),
                )
                db.execute(
                    """INSERT INTO task_events
                    (task_id,sequence,event_type,payload,created_at)
                    VALUES (?,?,'finished',?,?)""",
                    (row["id"], sequence, '{"reason":"executor_restart"}', now),
                )
            db.commit()
            return len(rows)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    async def recent_for_session(self, owner, session_id, *, executor, limit=10):
        owner = self._owner(owner)
        if executor not in _EXECUTORS or not 1 <= limit <= 100:
            raise ValueError("Invalid task history query")
        return await asyncio.to_thread(
            self._recent_for_session, owner, session_id, executor, limit
        )

    def _recent_for_session(self, owner, session_id, executor, limit):
        db = self._connect()
        try:
            rows = db.execute(
                """SELECT t.id,t.status,t.request_id,t.created_at,t.finished_at,e.payload
                FROM app_tasks t JOIN task_events e ON e.task_id=t.id AND e.sequence=1
                WHERE t.owner_namespace=? AND t.owner_user_id=? AND t.owner_scope_id=?
                AND t.session_id=? AND t.executor=? ORDER BY t.created_at DESC,t.id DESC LIMIT ?""",
                (*owner, session_id, executor, limit),
            ).fetchall()
            return [
                {
                    **{
                        key: row[key]
                        for key in (
                            "id",
                            "status",
                            "request_id",
                            "created_at",
                            "finished_at",
                        )
                    },
                    "prompt": json.loads(row["payload"]).get("prompt", ""),
                }
                for row in rows
            ]
        finally:
            db.close()

    async def active_for_session(
        self,
        owner: tuple[str, str, str],
        session_id: str,
        *,
        executor: str | None = None,
    ) -> dict[str, Any] | None:
        owner = self._owner(owner)
        if executor is not None and executor not in _EXECUTORS:
            raise ValueError("Invalid executor")
        return await asyncio.to_thread(
            self._active_for_session, owner, session_id, executor
        )

    def _active_for_session(self, owner, session_id, executor):
        db = self._connect()
        try:
            sql = """SELECT id,executor,session_id,executor_task_id,status
                FROM app_tasks
                WHERE owner_namespace=? AND owner_user_id=? AND owner_scope_id=?
                AND session_id=? AND status IN ('queued','running','waiting_approval')"""
            params = (*owner, session_id)
            if executor:
                sql += " AND executor=?"
                params += (executor,)
            row = db.execute(
                sql + " ORDER BY created_at DESC LIMIT 1", params
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            db.close()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")
