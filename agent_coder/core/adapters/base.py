"""Adapter contract. Adapters know nothing about git, tests or the journal."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent_coder.core.events import Event

# Rules the core gives every agent. Same text for all adapters.
AGENT_RULES = (
    "Ты работаешь внутри системы agent-coder. Коммит и push делает система "
    "после твоей работы и проверок: не запускай git commit, git push и не "
    "пытайся обойти ограничения окружения. Просто сделай правки и кратко "
    "опиши, что изменил. Отвечай по-русски."
)


@dataclass(frozen=True, slots=True)
class RunRequest:
    workspace: Path
    prompt: str
    resume_id: str | None = None
    model: str | None = None
    effort: str | None = None  # reasoning effort, adapter-specific values
    verbosity: str | None = None  # answer detail; only some agents support it


@dataclass(frozen=True, slots=True)
class Command:
    """What to run. The caller wraps `argv` in the sandbox."""

    argv: list[str]
    stdin: str
    env: dict[str, str]
    state_dir: Path


class AgentAdapter(Protocol):
    name: str

    def command(self, request: RunRequest) -> Command: ...

    def parse(self, line: str) -> list[Event]: ...


def read_events(adapter: AgentAdapter, lines: Iterable[str]) -> Iterator[Event]:
    """Translate a whole stream. Ending without a result is a failure."""
    finished = False
    for line in lines:
        for event in adapter.parse(line):
            finished = finished or event.kind in ("done", "error")
            yield event
    if not finished:
        yield Event("error", "Агент завершился без результата")
