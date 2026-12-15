from dataclasses import FrozenInstanceError

import pytest

from agent_coder.codex.errors import InvalidTransition
from agent_coder.codex.models import (
    ACTIVE_STATUSES,
    OwnerRef,
    SessionStatus,
    TaskStatus,
    check_session_transition,
    check_task_transition,
)


def test_owner_is_immutable_and_validated():
    owner = OwnerRef("cli", "u", "local")
    with pytest.raises(FrozenInstanceError):
        owner.user_id = "other"  # type: ignore[misc]  # Verify runtime immutability.
    for value in ("", " ", "x" * 257, "x\0y", None):
        with pytest.raises(ValueError):
            OwnerRef("cli", value, "local")  # type: ignore[arg-type]  # Include None.


@pytest.mark.parametrize("current", TaskStatus)
def test_task_edges(current):
    allowed = {
        "queued": "starting cancelled",
        "starting": "running cancelling failed interrupted unknown",
        "running": "cancelling finalizing unknown",
        "cancelling": "finalizing interrupted unknown",
        "finalizing": "completed failed interrupted unknown",
    }
    assert (current in ACTIVE_STATUSES) == (current.value in allowed)
    for target in TaskStatus:
        if target.value in allowed.get(current.value, "").split():
            check_task_transition(current, target)
        else:
            with pytest.raises(InvalidTransition):
                check_task_transition(current, target)


@pytest.mark.parametrize("current", SessionStatus)
def test_session_edges(current):
    for target in SessionStatus:
        if current == SessionStatus.ARCHIVED or current == target:
            with pytest.raises(InvalidTransition):
                check_session_transition(current, target)
        else:
            check_session_transition(current, target)
