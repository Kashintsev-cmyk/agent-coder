"""Owner-scoped Codex metadata store. No prompts, RPC payloads or credentials.

Use one async context per store. Each connection lives on its own worker.
Writers reserve SQLite's write lock before reading any state they will change.
"""

import asyncio
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from uuid import uuid4

from .errors import Conflict, InvalidTransition, NotFound, SchemaError, StoreError
from .model_settings import ModelSettings, valid_effort, valid_model
from .models import (
    ACTIVE_STATUSES,
    CodexSession,
    CodexTask,
    ErrorCode,
    OwnerRef,
    SessionStatus,
    TaskStatus,
    check_id,
    check_session_transition,
    check_task_transition,
)

# Append migrations only. Execute statements individually: executescript can
# implicitly commit the caller's transaction. Keep historical values fixed.
_MIGRATIONS = (
    (
        """CREATE TABLE codex_sessions (
            id TEXT PRIMARY KEY NOT NULL,
            namespace TEXT NOT NULL, user_id TEXT NOT NULL, scope_id TEXT NOT NULL,
            workspace TEXT NOT NULL, workspace_key TEXT NOT NULL,
            thread_id TEXT UNIQUE,
            status TEXT NOT NULL CHECK(status IN ('ready','needs_review','archived')),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            last_task_id TEXT REFERENCES codex_tasks(id),
            revision INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE codex_tasks (
            id TEXT PRIMARY KEY NOT NULL,
            session_id TEXT NOT NULL REFERENCES codex_sessions(id),
            request_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN (
                'queued','starting','running','cancelling','finalizing',
                'completed','failed','cancelled','interrupted','unknown')),
            thread_id TEXT, turn_id TEXT, manager_instance_id TEXT,
            created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
            error_code TEXT, revision INTEGER NOT NULL DEFAULT 0,
            UNIQUE(session_id, request_id), UNIQUE(thread_id, turn_id),
            CHECK (turn_id IS NULL OR thread_id IS NOT NULL),
            CHECK (status NOT IN ('running','completed') OR turn_id IS NOT NULL)
        )""",
        """CREATE UNIQUE INDEX one_active_task ON codex_tasks(session_id)
            WHERE status IN ('queued','starting','running','cancelling','finalizing')""",
        """CREATE INDEX session_owner ON codex_sessions(namespace,user_id,scope_id)""",
    ),
    # Rebuild both tables to replace the v1 UNIQUE constraints. Defer the
    # last_task_id back-reference until all tasks have been copied.
    (
        "ALTER TABLE codex_sessions RENAME TO sessions_v1",
        "ALTER TABLE codex_tasks RENAME TO tasks_v1",
        """CREATE TABLE codex_sessions (
            id TEXT PRIMARY KEY NOT NULL,
            namespace TEXT NOT NULL, user_id TEXT NOT NULL, scope_id TEXT NOT NULL,
            workspace TEXT NOT NULL, workspace_key TEXT NOT NULL,
            thread_id TEXT,
            status TEXT NOT NULL CHECK(status IN ('ready','needs_review','archived')),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            last_task_id TEXT REFERENCES codex_tasks(id) DEFERRABLE INITIALLY DEFERRED,
            revision INTEGER NOT NULL DEFAULT 0,
            profile_id TEXT NOT NULL DEFAULT 'default' CHECK(length(trim(profile_id)) BETWEEN 1 AND 256),
            UNIQUE(profile_id, thread_id), UNIQUE(id, profile_id)
        )""",
        """CREATE TABLE codex_tasks (
            id TEXT PRIMARY KEY NOT NULL,
            session_id TEXT NOT NULL, request_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN (
                'queued','starting','running','cancelling','finalizing',
                'completed','failed','cancelled','interrupted','unknown')),
            thread_id TEXT, turn_id TEXT, manager_instance_id TEXT,
            created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
            error_code TEXT, revision INTEGER NOT NULL DEFAULT 0,
            profile_id TEXT NOT NULL,
            FOREIGN KEY(session_id, profile_id) REFERENCES codex_sessions(id, profile_id),
            UNIQUE(session_id, request_id), UNIQUE(profile_id, turn_id),
            CHECK (turn_id IS NULL OR thread_id IS NOT NULL),
            CHECK (status NOT IN ('running','completed') OR turn_id IS NOT NULL)
        )""",
        "INSERT INTO codex_sessions SELECT *, 'default' FROM sessions_v1",
        "INSERT INTO codex_tasks SELECT *, 'default' FROM tasks_v1",
        "UPDATE sessions_v1 SET last_task_id=NULL",
        "DROP TABLE tasks_v1",
        "DROP TABLE sessions_v1",
        """CREATE UNIQUE INDEX one_active_task ON codex_tasks(session_id)
            WHERE status IN ('queued','starting','running','cancelling','finalizing')""",
        """CREATE INDEX session_owner ON codex_sessions(namespace,user_id,scope_id)""",
        """CREATE TRIGGER immutable_profile BEFORE UPDATE OF profile_id ON codex_sessions
            WHEN NEW.profile_id IS NOT OLD.profile_id
            BEGIN SELECT RAISE(ABORT, 'Immutable session profile'); END""",
    ),
    ("ALTER TABLE codex_sessions ADD COLUMN directory_key TEXT",),
    (
        "ALTER TABLE codex_sessions ADD COLUMN write_enabled INTEGER NOT NULL "
        "DEFAULT 0 CHECK(write_enabled IN (0,1))",
    ),
    (
        "ALTER TABLE codex_sessions ADD COLUMN model_override INTEGER NOT NULL DEFAULT 0 CHECK(model_override IN (0,1))",
        "ALTER TABLE codex_sessions ADD COLUMN model TEXT",
        "ALTER TABLE codex_sessions ADD COLUMN reasoning_effort TEXT",
        "ALTER TABLE codex_sessions ADD COLUMN next_model TEXT",
        "ALTER TABLE codex_sessions ADD COLUMN next_effort TEXT",
        "ALTER TABLE codex_tasks ADD COLUMN model TEXT",
        "ALTER TABLE codex_tasks ADD COLUMN reasoning_effort TEXT",
        "ALTER TABLE codex_tasks ADD COLUMN reported_model TEXT",
        "ALTER TABLE codex_tasks ADD COLUMN reported_effort TEXT",
        """CREATE TABLE codex_model_defaults (
            namespace TEXT NOT NULL, user_id TEXT NOT NULL, scope_id TEXT NOT NULL,
            profile_id TEXT NOT NULL, model TEXT, reasoning_effort TEXT,
            PRIMARY KEY(namespace,user_id,scope_id,profile_id)
        )""",
    ),
)
SCHEMA_VERSION = len(_MIGRATIONS)


def _migrate(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not 0 <= version <= SCHEMA_VERSION:
        raise SchemaError("Unsupported Codex schema version")
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    required = {"codex_sessions", "codex_tasks"}
    shared_tables = {"app_tasks", "task_events", "task_journal_meta"}
    unexpected = tables - shared_tables
    if (version == 0 and unexpected) or (version > 0 and not required <= tables):
        raise SchemaError("Unexpected shared metadata database schema")
    for number in range(version, SCHEMA_VERSION):
        for statement in _MIGRATIONS[number]:
            db.execute(statement)
        db.execute(f"PRAGMA user_version = {number + 1}")


def _session(row: sqlite3.Row | None) -> CodexSession:
    if row is None:
        raise NotFound("Session unavailable")
    return CodexSession(
        id=row["id"],
        owner=OwnerRef(row["namespace"], row["user_id"], row["scope_id"]),
        profile_id=row["profile_id"],
        write_enabled=bool(row["write_enabled"]),
        model_settings=ModelSettings(row["model"], row["reasoning_effort"])
        if row["model_override"]
        else None,
        next_model_settings=ModelSettings(row["next_model"], row["next_effort"])
        if row["next_model"] is not None
        else None,
        workspace=Path(row["workspace"]),
        workspace_key=row["workspace_key"],
        directory_key=row["directory_key"],
        thread_id=row["thread_id"],
        status=SessionStatus(row["status"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        last_task_id=row["last_task_id"],
        revision=row["revision"],
    )


def _task(row: sqlite3.Row | None) -> CodexTask:
    if row is None:
        raise NotFound("Task unavailable")
    return CodexTask(
        id=row["id"],
        session_id=row["session_id"],
        request_id=row["request_id"],
        thread_id=row["thread_id"],
        turn_id=row["turn_id"],
        manager_instance_id=row["manager_instance_id"],
        status=TaskStatus(row["status"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        started_at=datetime.fromisoformat(row["started_at"])
        if row["started_at"]
        else None,
        finished_at=datetime.fromisoformat(row["finished_at"])
        if row["finished_at"]
        else None,
        error_code=ErrorCode(row["error_code"]) if row["error_code"] else None,
        model_settings=ModelSettings(row["model"], row["reasoning_effort"]),
        reported_model=row["reported_model"],
        reported_effort=row["reported_effort"],
        revision=row["revision"],
    )


def _get_session(
    db: sqlite3.Connection, owner: OwnerRef, session_id: str
) -> CodexSession:
    return _session(
        db.execute(
            """SELECT * FROM codex_sessions WHERE id=? AND namespace=? AND user_id=? AND scope_id=?""",
            (session_id, owner.namespace, owner.user_id, owner.scope_id),
        ).fetchone()
    )


def _get_task(db: sqlite3.Connection, owner: OwnerRef, task_id: str) -> CodexTask:
    return _task(
        db.execute(
            """SELECT t.* FROM codex_tasks t JOIN codex_sessions s ON t.session_id=s.id
           WHERE t.id=? AND s.namespace=? AND s.user_id=? AND s.scope_id=?""",
            (task_id, owner.namespace, owner.user_id, owner.scope_id),
        ).fetchone()
    )


class SessionStore:
    """Single-use async context for a dedicated local SQLite file.

    Supply opaque, non-secret identifiers. A cancellation racing COMMIT can
    leave a committed write. Retry creation with the same request ID, or
    reload the persisted revision before attempting another transition.
    """

    def __init__(self, path: Path):
        self.path = path
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="codex-store")
        self._db: sqlite3.Connection | None = None
        self._started = False
        self._ready = False

    def _open(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with suppress(FileExistsError):
            self.path.touch(mode=0o600, exist_ok=False)
        self._db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")

    def _close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    async def __aenter__(self) -> "SessionStore":
        if self._started:
            raise StoreError("Single-use store")
        self._started = True
        try:
            await asyncio.get_running_loop().run_in_executor(self._pool, self._open)
            await self._execute(_migrate, write=True)
            self._ready = True
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *exc: object) -> None:
        self._ready = False
        try:
            await asyncio.shield(
                asyncio.get_running_loop().run_in_executor(self._pool, self._close)
            )
        finally:
            self._pool.shutdown(wait=True)

    async def _execute[R](
        self, operation: Callable[[sqlite3.Connection], R], *, write: bool = False
    ) -> R:
        if not self._ready and operation is not _migrate:
            raise StoreError("Store not open")
        cancelled = Event()

        def run() -> R:
            db = self._db
            if not (db is not None):
                raise RuntimeError("Database unavailable")
            try:
                with db:
                    if write:
                        db.execute("BEGIN IMMEDIATE")
                    if cancelled.is_set():
                        raise asyncio.CancelledError
                    result = operation(db)
                    if cancelled.is_set():
                        raise asyncio.CancelledError
                    return result
            except sqlite3.IntegrityError as exc:
                raise Conflict("Metadata constraint violation") from exc
            except sqlite3.Error as exc:
                raise StoreError("SQLite operation failed") from exc

        try:
            return await asyncio.get_running_loop().run_in_executor(self._pool, run)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def create_session(
        self,
        owner: OwnerRef,
        workspace: Path,
        *,
        workspace_key: str,
        directory_key: str | None = None,
        profile_id: str = "default",
        write_enabled: bool = False,
    ) -> CodexSession:
        if not isinstance(write_enabled, bool):
            raise ValueError("Invalid access mode")
        check_id(profile_id)
        check_id(workspace_key)
        path = workspace.resolve(strict=True)
        if not path.is_dir():
            raise ValueError("Workspace must be a directory")

        def create(db: sqlite3.Connection) -> CodexSession:
            sid = uuid4().hex
            now = datetime.now(UTC).isoformat()
            db.execute(
                """INSERT INTO codex_sessions
                (id,namespace,user_id,scope_id,workspace,workspace_key,directory_key,profile_id,write_enabled,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'ready',?,?)""",
                (
                    sid,
                    owner.namespace,
                    owner.user_id,
                    owner.scope_id,
                    str(path),
                    workspace_key,
                    directory_key,
                    profile_id,
                    int(write_enabled),
                    now,
                    now,
                ),
            )
            return _get_session(db, owner, sid)

        return await self._execute(create, write=True)

    async def set_write(
        self, owner: OwnerRef, session_id: str, enabled: bool, *, revision: int
    ) -> CodexSession:
        """Update an owner-scoped preference only while the session is idle."""
        if not isinstance(enabled, bool):
            raise ValueError("Invalid access mode")

        def update(db: sqlite3.Connection) -> CodexSession:
            session = _get_session(db, owner, session_id)
            if session.revision != revision:
                raise Conflict("Stale session revision")
            if enabled and session.status != SessionStatus.READY:
                raise Conflict("Write unavailable")
            if (
                session.last_task_id
                and _get_task(db, owner, session.last_task_id).status in ACTIVE_STATUSES
            ):
                raise Conflict("Session still active")
            db.execute(
                """UPDATE codex_sessions SET write_enabled=?, updated_at=?,
                   revision=revision+1 WHERE id=?""",
                (int(enabled), datetime.now(UTC).isoformat(), session_id),
            )
            return _get_session(db, owner, session_id)

        return await self._execute(update, write=True)

    async def model_defaults(
        self, owner: OwnerRef, profile: str
    ) -> ModelSettings | None:
        check_id(profile)

        def read(db: sqlite3.Connection) -> ModelSettings | None:
            row = db.execute(
                """SELECT model,reasoning_effort FROM codex_model_defaults
                WHERE namespace=? AND user_id=? AND scope_id=? AND profile_id=?""",
                (owner.namespace, owner.user_id, owner.scope_id, profile),
            ).fetchone()
            return ModelSettings(row[0], row[1]) if row is not None else None

        return await self._execute(read)

    async def set_model_defaults(
        self, owner: OwnerRef, profile: str, settings: ModelSettings
    ) -> None:
        check_id(profile)

        def update(db: sqlite3.Connection) -> None:
            db.execute(
                """INSERT INTO codex_model_defaults
                (namespace,user_id,scope_id,profile_id,model,reasoning_effort)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(namespace,user_id,scope_id,profile_id) DO UPDATE
                SET model=excluded.model,reasoning_effort=excluded.reasoning_effort""",
                (
                    owner.namespace,
                    owner.user_id,
                    owner.scope_id,
                    profile,
                    settings.model,
                    settings.effort,
                ),
            )

        await self._execute(update, write=True)

    async def set_model_settings(
        self,
        owner: OwnerRef,
        session_id: str,
        settings: ModelSettings | None,
        *,
        revision: int,
    ) -> CodexSession:
        def update(db: sqlite3.Connection) -> CodexSession:
            session = _get_session(db, owner, session_id)
            if session.revision != revision or session.status != SessionStatus.READY:
                raise Conflict("Stale or unavailable session")
            if (
                session.last_task_id
                and _get_task(db, owner, session.last_task_id).status in ACTIVE_STATUSES
            ):
                raise Conflict("Session still active")
            db.execute(
                """UPDATE codex_sessions SET model_override=?, model=?, reasoning_effort=?,
                next_model=NULL,next_effort=NULL,updated_at=?,revision=revision+1 WHERE id=?""",
                (
                    int(settings is not None),
                    settings.model if settings else None,
                    settings.effort if settings else None,
                    datetime.now(UTC).isoformat(),
                    session_id,
                ),
            )
            return _get_session(db, owner, session_id)

        return await self._execute(update, write=True)

    async def set_next_model_settings(
        self,
        owner: OwnerRef,
        session_id: str,
        settings: ModelSettings | None,
        *,
        revision: int,
    ) -> CodexSession:
        if settings is not None and (settings.model is None or settings.effort is None):
            raise ValueError("Next task needs an explicit model and effort")

        def update(db: sqlite3.Connection) -> CodexSession:
            session = _get_session(db, owner, session_id)
            if session.revision != revision or session.status != SessionStatus.READY:
                raise Conflict("Stale or unavailable session")
            if (
                session.last_task_id
                and _get_task(db, owner, session.last_task_id).status in ACTIVE_STATUSES
            ):
                raise Conflict("Session still active")
            db.execute(
                """UPDATE codex_sessions SET next_model=?,next_effort=?,
                updated_at=?,revision=revision+1 WHERE id=?""",
                (
                    settings.model if settings else None,
                    settings.effort if settings else None,
                    datetime.now(UTC).isoformat(),
                    session_id,
                ),
            )
            return _get_session(db, owner, session_id)

        return await self._execute(update, write=True)

    async def bind_directory(self, session: CodexSession, key: str) -> CodexSession:
        """Pin a legacy directory once, preserving the shared root and thread."""

        def bind(db: sqlite3.Connection) -> CodexSession:
            db.execute(
                "UPDATE codex_sessions SET directory_key=? WHERE id=? AND directory_key IS NULL",
                (key, session.id),
            )
            return _get_session(db, session.owner, session.id)

        return await self._execute(bind, write=True)

    async def get_session(self, owner: OwnerRef, session_id: str) -> CodexSession:
        return await self._execute(lambda db: _get_session(db, owner, session_id))

    async def list_sessions(self, owner: OwnerRef) -> list[CodexSession]:
        return await self._execute(
            lambda db: [
                _session(r)
                for r in db.execute(
                    """SELECT * FROM codex_sessions WHERE namespace=? AND user_id=? AND scope_id=?
            ORDER BY created_at,id""",
                    (owner.namespace, owner.user_id, owner.scope_id),
                )
            ]
        )

    async def get_task(self, owner: OwnerRef, task_id: str) -> CodexTask:
        return await self._execute(lambda db: _get_task(db, owner, task_id))

    async def transition_session(
        self, owner: OwnerRef, session_id: str, target: SessionStatus, *, revision: int
    ) -> CodexSession:
        def update(db: sqlite3.Connection) -> CodexSession:
            session = _get_session(db, owner, session_id)
            if session.revision != revision:
                raise Conflict("Stale session revision")
            check_session_transition(session.status, target)
            if (
                session.last_task_id
                and _get_task(db, owner, session.last_task_id).status in ACTIVE_STATUSES
            ):
                raise Conflict("Session still active")
            db.execute(
                """UPDATE codex_sessions SET status=?, updated_at=?,revision=revision+1 WHERE id=?""",
                (target, datetime.now(UTC).isoformat(), session_id),
            )
            return _get_session(db, owner, session_id)

        return await self._execute(update, write=True)

    async def create_task(
        self,
        owner: OwnerRef,
        session_id: str,
        *,
        request_id: str,
        settings: ModelSettings | None = None,
    ) -> CodexTask:
        """Retry with the same opaque request ID to retrieve the original task."""
        if settings is None:
            settings = ModelSettings()
        check_id(request_id)

        def create(db: sqlite3.Connection) -> CodexTask:
            session = _get_session(db, owner, session_id)
            previous = db.execute(
                "SELECT * FROM codex_tasks WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            ).fetchone()
            if previous:
                return _task(previous)
            if session.status != SessionStatus.READY:
                raise Conflict("Session unavailable for new tasks")
            if (
                session.next_model_settings is not None
                and session.next_model_settings != settings
            ):
                raise Conflict("Next-task model settings changed")
            tid = uuid4().hex
            now = datetime.now(UTC).isoformat()
            db.execute(
                """INSERT INTO codex_tasks
                (id,session_id,request_id,status,thread_id,created_at,profile_id,model,reasoning_effort)
                VALUES (?,?,?,'queued',?,?,?,?,?)""",
                (
                    tid,
                    session_id,
                    request_id,
                    session.thread_id,
                    now,
                    session.profile_id,
                    settings.model,
                    settings.effort,
                ),
            )
            db.execute(
                """UPDATE codex_sessions SET last_task_id=?, updated_at=?,revision=revision+1,
                next_model=NULL,next_effort=NULL WHERE id=?""",
                (tid, now, session_id),
            )
            return _get_task(db, owner, tid)

        return await self._execute(create, write=True)

    async def record_reported_model(
        self,
        owner: OwnerRef,
        task_id: str,
        *,
        revision: int,
        model: str | None,
        effort: str | None,
    ) -> CodexTask:
        def update(db: sqlite3.Connection) -> CodexTask:
            task = _get_task(db, owner, task_id)
            if task.revision != revision or task.status != TaskStatus.STARTING:
                raise Conflict("Task not starting or stale revision")
            db.execute(
                """UPDATE codex_tasks SET reported_model=?,reported_effort=?,
                revision=revision+1 WHERE id=?""",
                (
                    model if valid_model(model) else None,
                    effort if valid_effort(effort) else None,
                    task_id,
                ),
            )
            return _get_task(db, owner, task_id)

        return await self._execute(update, write=True)

    async def bind_thread(
        self, owner: OwnerRef, task_id: str, thread_id: str, *, revision: int
    ) -> CodexTask:
        """Persist the verified binding atomically before turn/start."""
        check_id(thread_id)

        def bind(db: sqlite3.Connection) -> CodexTask:
            task = _get_task(db, owner, task_id)
            if task.revision != revision or task.status != TaskStatus.STARTING:
                raise Conflict("Task not starting or stale revision")
            if task.thread_id is not None:
                if task.thread_id != thread_id:
                    raise Conflict("Thread mismatch")
                return task
            db.execute(
                """UPDATE codex_sessions SET thread_id=?,updated_at=?,revision=revision+1 WHERE id=?""",
                (thread_id, datetime.now(UTC).isoformat(), task.session_id),
            )
            db.execute(
                "UPDATE codex_tasks SET thread_id=?,revision=revision+1 WHERE id=?",
                (thread_id, task_id),
            )
            return _get_task(db, owner, task_id)

        return await self._execute(bind, write=True)

    async def transition_task(
        self,
        owner: OwnerRef,
        task_id: str,
        target: TaskStatus,
        *,
        revision: int,
        turn_id: str | None = None,
        manager_instance_id: str | None = None,
        error_code: ErrorCode | None = None,
    ) -> CodexTask:
        def update(db: sqlite3.Connection) -> CodexTask:
            task = _get_task(db, owner, task_id)
            if task.revision != revision:
                raise Conflict("Stale task revision")
            check_task_transition(task.status, target)
            if target == TaskStatus.RUNNING:
                if not task.thread_id or not turn_id:
                    raise InvalidTransition("Missing thread or turn")
                check_id(turn_id)
            elif turn_id is not None:
                raise InvalidTransition("Unexpected turn ID")
            if manager_instance_id is not None:
                check_id(manager_instance_id)
                if target != TaskStatus.STARTING:
                    raise InvalidTransition("Unexpected manager ID")
            if error_code is not None and (
                not isinstance(error_code, ErrorCode)
                or target in ACTIVE_STATUSES
                or target == TaskStatus.COMPLETED
            ):
                raise InvalidTransition("Unexpected error code")
            now = datetime.now(UTC).isoformat()
            db.execute(
                """UPDATE codex_tasks SET status=?, revision=revision+1,
                manager_instance_id=coalesce(?,manager_instance_id),turn_id=coalesce(?,turn_id),
                started_at=coalesce(started_at,?),finished_at=?,error_code=? WHERE id=?""",
                (
                    target,
                    manager_instance_id,
                    turn_id,
                    now if target == TaskStatus.STARTING else None,
                    None if target in ACTIVE_STATUSES else now,
                    error_code,
                    task_id,
                ),
            )
            if target not in ACTIVE_STATUSES:
                status = (
                    SessionStatus.NEEDS_REVIEW
                    if target == TaskStatus.UNKNOWN
                    else SessionStatus.READY
                )
                db.execute(
                    """UPDATE codex_sessions SET updated_at=?,status=?,revision=revision+1 WHERE id=?""",
                    (now, status, task.session_id),
                )
            return _get_task(db, owner, task_id)

        return await self._execute(update, write=True)

    async def find_request(
        self, owner: OwnerRef, session_id: str, request_id: str
    ) -> CodexTask | None:
        def find(db: sqlite3.Connection) -> CodexTask | None:
            row = db.execute(
                """SELECT t.* FROM codex_tasks t JOIN codex_sessions s ON t.session_id=s.id
                WHERE s.namespace=? AND s.user_id=? AND s.scope_id=? AND t.session_id=? AND t.request_id=?""",
                (
                    owner.namespace,
                    owner.user_id,
                    owner.scope_id,
                    session_id,
                    request_id,
                ),
            ).fetchone()
            return _task(row) if row else None

        return await self._execute(find)

    async def recover_default(self, profile: str = "default") -> None:
        """Only the exclusive manager may reconcile abandoned profile tasks."""

        def recover(db: sqlite3.Connection) -> None:
            now = datetime.now(UTC).isoformat()
            for row in db.execute(
                """SELECT id,session_id,status FROM codex_tasks
                WHERE profile_id=? AND status IN
                ('queued','starting','running','cancelling','finalizing')""",
                (profile,),
            ).fetchall():
                status = (
                    TaskStatus.CANCELLED
                    if row["status"] == "queued"
                    else TaskStatus.UNKNOWN
                )
                check_task_transition(TaskStatus(row["status"]), status)
                db.execute(
                    """UPDATE codex_tasks SET status=?,error_code=?,finished_at=?,revision=revision+1
                    WHERE id=?""",
                    (status, ErrorCode.MANAGER_RESTART, now, row["id"]),
                )
                db.execute(
                    """UPDATE codex_sessions SET updated_at=?,revision=revision+1,
                    status=CASE WHEN ? THEN 'needs_review' ELSE status END WHERE id=?""",
                    (now, status == TaskStatus.UNKNOWN, row["session_id"]),
                )

        await self._execute(recover, write=True)

    async def needs_review(self, workspace_key: str) -> bool:
        return await self._execute(
            lambda db: (
                db.execute(
                    """SELECT 1 FROM codex_sessions WHERE workspace_key=? AND status='needs_review' LIMIT 1""",
                    (workspace_key,),
                ).fetchone()
                is not None
            )
        )
