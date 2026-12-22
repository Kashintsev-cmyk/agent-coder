"""Events every agent adapter translates its CLI output into."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

EventKind = Literal["session", "message", "activity", "usage", "done", "error"]


@dataclass(frozen=True, slots=True)
class Event:
    """`text` is safe to show; `data` holds structured values for the core."""

    kind: EventKind
    text: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)
