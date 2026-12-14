"""Локальный доступ к активной и архивной истории сессии."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agent_coder.agent import history_archive
from agent_coder.agent.session import content_to_text


@dataclass(frozen=True)
class HistoryEntry:
    message_id: str
    source: Literal["active", "archive"]
    message: dict[str, Any]

    @property
    def role(self) -> str:
        return str(self.message.get("role", "?"))

    @property
    def text(self) -> str:
        """Текст сообщения, включая имена и аргументы инструментов."""
        parts = [content_to_text(self.message.get("content"))]

        for call in self.message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            if not isinstance(function, dict):
                continue
            name = function.get("name", "?")
            arguments = function.get("arguments", "")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            parts.append(f"[вызвал: {name}] {arguments}")

        return "\n".join(part for part in parts if part)


def message_id(message: dict[str, Any]) -> str:
    """Идентификатор неизменённого сообщения, независимый от хранилища."""
    payload = json.dumps(
        message,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _is_search_result(message: dict[str, Any]) -> bool:
    if message.get("role") == "tool":
        content = message.get("content")
        return isinstance(content, str) and content.startswith(
            "[tool_result tool=search_history"
        )

    if message.get("role") == "assistant":
        calls = message.get("tool_calls") or []
        return (
            bool(calls)
            and all(
                isinstance(call, dict)
                and isinstance(call.get("function"), dict)
                and call["function"].get("name") == "search_history"
                for call in calls
            )
            and not content_to_text(message.get("content")).strip()
        )

    return False


def iter_history(
    session_id: str,
    active: Sequence[dict[str, Any]] = (),
) -> Iterator[HistoryEntry]:
    """Сначала свежая активная история, затем архив в порядке записи."""
    seen: set[str] = set()

    for message in reversed(active):
        if _is_search_result(message):
            continue
        identifier = message_id(message)
        if identifier in seen:
            continue
        seen.add(identifier)
        yield HistoryEntry(identifier, "active", message)

    if not session_id:
        return

    for message in history_archive.iter_messages(session_id):
        if _is_search_result(message):
            continue
        identifier = message_id(message)
        if identifier in seen:
            continue
        seen.add(identifier)
        yield HistoryEntry(identifier, "archive", message)
