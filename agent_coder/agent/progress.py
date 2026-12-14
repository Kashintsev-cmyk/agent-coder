"""Состояние защиты от зацикливания."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from agent_coder.llm.types import ToolCall
from agent_coder.tools.registry import ReadFragment, ToolExecutionResult

_MAX_READ_DIGESTS = 4096


def result_fingerprint(outcome: ToolExecutionResult) -> str:
    """Stable result identity before history wrapping and archiving."""
    digest = hashlib.sha256()
    fields = (
        outcome.status.value,
        str(outcome.exit_code),
        str(outcome.possible_mutation),
        *sorted(outcome.changed_paths),
        outcome.output,
    )
    for value in fields:
        encoded = value.encode("utf-8", errors="replace")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass
class ProgressState:
    iterations_since_progress: int
    consecutive_errors: int
    prev_call_sig: str | None
    identical_streak: int
    seen_paths: set[str]
    read_coverage: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    read_digests: dict[str, str] = field(default_factory=dict)

    recent_signatures: list[str] = field(default_factory=list)

    discovery_digests: set[str] = field(default_factory=set)

    def observe_discovery(self, tool_name: str, output: str) -> bool:
        """Remember distinct successful discovery results."""
        digest = hashlib.sha256(
            f"{tool_name}:{output}".encode("utf-8", errors="replace")
        ).hexdigest()

        if digest in self.discovery_digests:
            return False

        self.discovery_digests.add(digest)
        return True

    def observe_signature(self, signature: str, *, repeats: int = 3) -> int:
        """Return detected cycle length (1-3), or zero."""
        repeats = max(2, repeats)
        digest = hashlib.sha256(signature.encode("utf-8", errors="replace")).hexdigest()

        self.recent_signatures.append(digest)
        self.recent_signatures = self.recent_signatures[-3 * repeats :]

        if digest == self.prev_call_sig:
            self.identical_streak += 1
        else:
            self.identical_streak = 1

        self.prev_call_sig = digest

        for period in (1, 2, 3):
            required = period * repeats
            if len(self.recent_signatures) < required:
                continue

            window = self.recent_signatures[-required:]
            if window == window[:period] * repeats:
                return period

        return 0

    def observe_read(self, fragment: ReadFragment) -> bool:
        """Учитывать новые строки и изменение известного фрагмента."""
        start, end = fragment.start, fragment.end
        if end == start == 0 and fragment.digest == "empty":
            return self.observe_discovery("empty_file", fragment.path)
        if end <= start:
            return False

        ranges = self.read_coverage.setdefault(fragment.path, [])
        covered = any(left <= start and right >= end for left, right in ranges)

        key = f"{fragment.path}:{start}:{end}"
        previous = self.read_digests.get(key)
        # Refresh insertion order for recently observed fragments.
        self.read_digests.pop(key, None)
        self.read_digests[key] = fragment.digest

        while len(self.read_digests) > _MAX_READ_DIGESTS:
            del self.read_digests[next(iter(self.read_digests))]

        merged: list[tuple[int, int]] = []
        for left, right in sorted([*ranges, (start, end)]):
            if merged and left <= merged[-1][1]:
                merged[-1] = (
                    merged[-1][0],
                    max(merged[-1][1], right),
                )
            else:
                merged.append((left, right))

        self.read_coverage[fragment.path] = merged

        return not covered or (previous is not None and previous != fragment.digest)

    @classmethod
    def restore(cls, watchdog: dict[str, Any]) -> ProgressState:
        return cls(
            iterations_since_progress=int(watchdog.get("iterations_since_progress", 0)),
            consecutive_errors=int(watchdog.get("consecutive_errors", 0)),
            prev_call_sig=watchdog.get("prev_call_sig"),
            identical_streak=int(watchdog.get("identical_streak", 0)),
            seen_paths=set(watchdog.get("seen_paths", [])),
            read_coverage={
                path: [(int(a), int(b)) for a, b in ranges]
                for path, ranges in watchdog.get("read_coverage", {}).items()
            },
            read_digests=dict(watchdog.get("read_digests", {})),
            recent_signatures=list(watchdog.get("recent_signatures", [])),
            discovery_digests=set(watchdog.get("discovery_digests", [])),
        )

    def persist(self, watchdog: dict[str, Any]) -> None:
        watchdog.update(
            {
                "iterations_since_progress": self.iterations_since_progress,
                "consecutive_errors": self.consecutive_errors,
                "prev_call_sig": self.prev_call_sig,
                "identical_streak": self.identical_streak,
                "seen_paths": sorted(self.seen_paths),
                "read_coverage": self.read_coverage,
                "read_digests": self.read_digests,
                "recent_signatures": self.recent_signatures,
                "discovery_digests": sorted(self.discovery_digests),
            }
        )


_READ_PATH_TOOLS: dict[str, str] = {
    "read_file": "path",
    # list_files читает args["path"] (см. tools/list_files.py: sub = args.get("path")),
    # а не "sub" — иначе ключ всегда list_files:. и прогресс не засчитывался
    # (loop в сессии 75f25748: 3x list_files sub=None → ложный watchdog).
    "list_files": "path",
    "search": "path",
}


def _read_path_key(tc: ToolCall) -> str | None:
    """Ключ «прочитанного пути» для read-only tool или None.

    Нормализуем: list_files без sub == list_files('.') — один и тот же
    корень, не новый прогресс (в сессии a1b0a44b было 3x agent/agent +
    3x '.' подряд — микро-loop, watchdog его пропускал).
    """
    arg_name = _READ_PATH_TOOLS.get(tc.name)
    if arg_name is None:
        return None
    raw = tc.arguments.get(arg_name)
    path = str(raw).strip() if raw else "."
    return f"{tc.name}:{path}"


def _read_path_keys(tc: ToolCall) -> list[str]:
    """Ключи прочитанных путей для вызова (read_files — по каждому пути).

    Ключ совпадает с read_file:<path>, поэтому повтор того же файла через
    read_file и read_files не считается новым прогрессом.
    """
    if tc.name == "read_files":
        raw = tc.arguments.get("paths")
        if not isinstance(raw, list):
            return []
        keys: list[str] = []
        for item in raw:
            path = item.get("path", "") if isinstance(item, dict) else item
            path = str(path).strip()
            if path:
                keys.append(f"read_file:{path}")
        return keys
    key = _read_path_key(tc)
    return [key] if key is not None else []
