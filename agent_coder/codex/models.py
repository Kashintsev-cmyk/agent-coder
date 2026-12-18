"""Immutable snapshots. All persisted timestamps are UTC."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from .errors import InvalidTransition
from .model_settings import ModelSettings


def check_id(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 256
        or "\0" in value
    ):
        raise ValueError("Invalid identifier")


@dataclass(frozen=True, slots=True)
class OwnerRef:
    namespace: str
    user_id: str
    scope_id: str

    def __post_init__(self) -> None:
        for part in (self.namespace, self.user_id, self.scope_id):
            check_id(part)


class SessionStatus(StrEnum):
    READY = "ready"
    NEEDS_REVIEW = "needs_review"
    ARCHIVED = "archived"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    CANCELLING = "cancelling"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


class ErrorCode(StrEnum):
    MANAGER_RESTART = "manager_restart"
    TIMEOUT = "timeout"
    PROTOCOL = "protocol"
    PROCESS = "process"
    CLEANUP = "cleanup"


S = SessionStatus
T = TaskStatus
_SESSION_EDGES = {
    S.READY: {S.NEEDS_REVIEW, S.ARCHIVED},
    S.NEEDS_REVIEW: {S.READY, S.ARCHIVED},
    S.ARCHIVED: set(),
}
_TASK_EDGES = {
    T.QUEUED: {T.STARTING, T.CANCELLED},
    T.STARTING: {T.RUNNING, T.CANCELLING, T.FAILED, T.INTERRUPTED, T.UNKNOWN},
    T.RUNNING: {T.CANCELLING, T.FINALIZING, T.UNKNOWN},
    T.CANCELLING: {T.FINALIZING, T.INTERRUPTED, T.UNKNOWN},
    T.FINALIZING: {T.COMPLETED, T.FAILED, T.INTERRUPTED, T.UNKNOWN},
}
ACTIVE_STATUSES = frozenset(_TASK_EDGES)


def check_session_transition(current: SessionStatus, target: SessionStatus) -> None:
    if not isinstance(target, SessionStatus) or target not in _SESSION_EDGES[current]:
        raise InvalidTransition("Invalid session transition")


def check_task_transition(current: TaskStatus, target: TaskStatus) -> None:
    if not isinstance(target, TaskStatus) or target not in _TASK_EDGES.get(
        current, set()
    ):
        raise InvalidTransition("Invalid task transition")


@dataclass(frozen=True, slots=True)
class CodexSession:
    id: str
    owner: OwnerRef
    workspace: Path
    workspace_key: str
    directory_key: str | None
    thread_id: str | None
    status: SessionStatus
    created_at: datetime
    updated_at: datetime
    last_task_id: str | None
    revision: int
    profile_id: str = "default"
    write_enabled: bool = False
    model_settings: ModelSettings | None = None
    next_model_settings: ModelSettings | None = None

    def __post_init__(self) -> None:
        check_id(self.profile_id)


@dataclass(frozen=True, slots=True)
class CodexTask:
    id: str
    session_id: str
    request_id: str
    status: TaskStatus
    thread_id: str | None
    turn_id: str | None
    manager_instance_id: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error_code: ErrorCode | None
    revision: int
    model_settings: ModelSettings = ModelSettings()
    reported_model: str | None = None
    reported_effort: str | None = None
