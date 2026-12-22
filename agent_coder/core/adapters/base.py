"""Adapter contract. Adapters know nothing about git, tests or the journal."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from agent_coder.core.events import Event

# Rules the core gives every agent. Same text for all adapters.
AGENT_RULES = (
    "Ты работаешь внутри системы agent-coder. Коммит и push делает система "
    "после твоей работы и проверок: не запускай git commit, git push и не "
    "пытайся обойти ограничения окружения. Просто сделай правки и кратко "
    "опиши, что изменил. Не упоминай в ответе коммиты и push: о них сообщит "
    "система. Отвечай по-русски."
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


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """One model as the agent CLI itself reports it."""

    slug: str
    name: str
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    verbosity: bool = False
    default_verbosity: str | None = None
    context_window: int | None = None
    extra: dict[str, str] = field(default_factory=dict)


_WORD = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def check_word(value: str | None, what: str) -> None:
    """Block flag injection; the catalog decides which values are valid."""
    if value is not None and not _WORD.fullmatch(value):
        raise ValueError(f"Недопустимое значение: {what}")


_CACHE: dict[str, tuple[float, list[ModelInfo]]] = {}


def cached_models(
    key: str, load: Callable[[], list[ModelInfo]], ttl: float = 3600
) -> list[ModelInfo]:
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        models = load()
    except (OSError, ValueError, RuntimeError):
        models = hit[1] if hit else []
    _CACHE[key] = (now, models)
    return models


class AgentAdapter(Protocol):
    name: str

    def models(self) -> list[ModelInfo]: ...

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
