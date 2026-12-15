"""Domain errors shared by the session models and store."""

from .transport import CodexError


class StoreError(CodexError):
    """Persistence or lifecycle failure."""


class SchemaError(StoreError):
    """Unsupported database schema."""


class NotFound(StoreError):
    """Missing record or owner mismatch. Do not disclose which."""


class Conflict(StoreError):
    """A stale revision, active task or conflicting binding."""


class InvalidTransition(Conflict):
    """Operation violates the state machine."""
