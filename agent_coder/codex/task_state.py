"""Bounded public snapshots of Codex execution."""

from collections import OrderedDict, deque
from dataclasses import dataclass, field

from agent_coder.codex.history import public_text, stream_snapshot


@dataclass
class TaskSnapshot:
    owner: int
    profile: str
    session_id: str
    task_id: str
    request_id: str
    prompt: str
    status: str = "running"
    output: str = ""
    events: deque = field(default_factory=lambda: deque(maxlen=32))
    sequence: int = 0
    finished: bool = False

    def update_output(self, text: str) -> None:
        if not self.finished:
            self.output = stream_snapshot(text)

    def assistant(self, text: str) -> None:
        if not self.finished:
            self.sequence += 1
            self.events.append(
                {
                    "id": self.sequence,
                    "type": "assistant",
                    "text": public_text(text),
                }
            )

    def reasoning(self, text: str) -> None:
        if not self.finished:
            self.sequence += 1
            self.events.append(
                {
                    "id": self.sequence,
                    "type": "reasoning",
                    "text": public_text(text, 12000),
                }
            )

    def finish(self, status: str, text: str) -> None:
        if not self.finished:
            self.output = public_text(text)
            self.status = status
            self.finished = True

    def read(self, after: int = 0) -> dict:
        return {
            "status": self.status,
            "output": self.output,
            "pending_approvals": [],
            "events": [dict(event) for event in self.events if event["id"] > after],
        }


class TaskRegistry:
    """In-memory snapshots; never consumes the manager event stream."""

    def __init__(self, limit: int = 32):
        if limit < 1:
            raise ValueError("Invalid registry limit")
        self.limit = limit
        self._items: OrderedDict[str, TaskSnapshot] = OrderedDict()

    def start(
        self,
        owner: int,
        profile: str,
        session_id: str,
        task_id: str,
        request_id: str,
        prompt: str,
    ) -> TaskSnapshot:
        if task_id in self._items:
            raise ValueError("Task already registered")
        while len(self._items) >= self.limit:
            old = next(
                (key for key, item in self._items.items() if item.finished),
                None,
            )
            if old is None:
                raise RuntimeError("Task registry full")
            del self._items[old]

        item = TaskSnapshot(
            owner,
            profile,
            session_id,
            task_id,
            request_id,
            public_text(prompt, 8000),
        )
        self._items[task_id] = item
        return item

    def get(self, owner: int, task_id: str) -> TaskSnapshot | None:
        item = self._items.get(task_id)
        return item if item is not None and item.owner == owner else None

    def active(self, owner: int, profile: str, session_id: str) -> TaskSnapshot | None:
        return next(
            (
                item
                for item in reversed(self._items.values())
                if item.owner == owner
                and item.profile == profile
                and item.session_id == session_id
                and not item.finished
            ),
            None,
        )

    def clear(self) -> None:
        self._items.clear()
