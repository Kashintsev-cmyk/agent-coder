"""Изолированные счётчики LLM-запросов одного прогона агента."""

import subprocess
import uuid
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any


@lru_cache(maxsize=1)
def agent_revision() -> str:
    """Ревизия рабочего дерева при первом обращении за процесс."""
    root = Path(__file__).resolve().parents[2]
    try:
        revision = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return revision + ("-dirty" if dirty else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


@dataclass
class RunTelemetry:
    calls: Counter[str] = field(default_factory=Counter)
    attempts: Counter[str] = field(default_factory=Counter)
    task_state: dict[str, Any] | None = None
    iterations: int = 0
    verifications: int = 0
    metrics_logged: bool = False
    revision: str = field(default_factory=agent_revision)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])

    def bind_task(self, task_state: dict[str, Any]) -> None:
        self.task_state = task_state

    def record(self, kind: str, source: str) -> None:
        counter = self.calls if kind == "calls" else self.attempts
        counter[source] += 1
        if self.task_state is not None:
            metrics = self.task_state.setdefault("llm_metrics", {})
            totals = metrics.setdefault(kind, {})
            totals[source] = int(totals.get(source, 0)) + 1

    def task_totals(self, kind: str) -> dict[str, int]:
        if self.task_state is None:
            return {}
        return dict(self.task_state.get("llm_metrics", {}).get(kind, {}))


current_run: ContextVar[RunTelemetry | None] = ContextVar(
    "llm_run_telemetry", default=None
)


def record_call(source: str) -> None:
    telemetry = current_run.get()
    if telemetry is not None:
        telemetry.record("calls", source)


def record_attempt(source: str) -> None:
    telemetry = current_run.get()
    if telemetry is not None:
        telemetry.record("attempts", source)
