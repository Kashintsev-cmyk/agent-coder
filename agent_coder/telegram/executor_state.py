"""Persistent executor selection, independent of Agent Coder sessions."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Literal

from agent_coder.config import config

Executor = Literal["agent", "codex", "claude", "gigachat"]

STATE_PATH = config.SESSIONS_DIR / "telegram_executors.json"


def codex_cli_available() -> bool:
    """Codex goes through the core: only the CLI is needed."""
    return shutil.which("codex") is not None


def codex_enabled() -> bool:
    return os.getenv("TELEGRAM_CODEX_ENABLED", "0") == "1"


def _load() -> dict[str, dict[str, str]]:
    if not STATE_PATH.exists():
        return {}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid executor state")
    return data


def _save(data: dict[str, dict[str, str]]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, STATE_PATH)


def get_executor(chat_id: int) -> Executor:
    value = _load().get(str(chat_id), {}).get("executor", "agent")
    if value == "agent":
        return "agent"
    if value == "codex":
        return "codex"
    if value in ("claude", "ollama"):  # "ollama" was replaced by Claude Code
        return "claude"
    if value == "gigachat":
        return "gigachat"
    raise ValueError("Invalid executor selection")


def set_executor(chat_id: int, executor: Executor) -> None:
    if executor not in ("agent", "codex", "claude", "gigachat"):
        raise ValueError("Invalid executor")
    if executor == "codex" and not codex_cli_available():
        raise ValueError("Codex is disabled")
    data = _load()
    data.setdefault(str(chat_id), {})["executor"] = executor
    _save(data)


def get_codex_session(chat_id: int) -> str | None:
    return _load().get(str(chat_id), {}).get("codex_session")


def set_codex_session(chat_id: int, session_id: str) -> None:
    if not session_id.strip():
        raise ValueError("Invalid session ID")
    data = _load()
    data.setdefault(str(chat_id), {})["codex_session"] = session_id
    _save(data)


def clear_codex_session(chat_id: int) -> None:
    data = _load()
    data.get(str(chat_id), {}).pop("codex_session", None)
    _save(data)


def pref(chat: int, key: str, default: str = "") -> str:
    return _load().get(str(chat), {}).get(key, default)


def update(chat: int, **values: str) -> None:
    data = _load()
    data.setdefault(str(chat), {}).update(values)
    _save(data)


def get_project(chat_id: int) -> Path | None:
    """Shared project selection, independent of the executor and its history."""
    value = pref(chat_id, "project")
    return Path(value) if value else None


def set_project(chat_id: int, workspace: Path) -> None:
    update(chat_id, project=str(workspace.resolve(strict=True)))


def matches_project(chat_id: int, workspace: str | Path) -> bool:
    selected = get_project(chat_id)
    return selected is None or Path(workspace).resolve() == selected


def _session_key(agent: str, project: Path) -> str:
    return f"{agent}_session:{project}"


def get_core_session(chat_id: int, agent: str, project: Path) -> str | None:
    """Agent CLI session for this chat and project: the dialog continues."""
    return _load().get(str(chat_id), {}).get(_session_key(agent, project)) or None


def set_core_session(chat_id: int, agent: str, project: Path, session_id: str) -> None:
    data = _load()
    data.setdefault(str(chat_id), {})[_session_key(agent, project)] = session_id
    _save(data)


def clear_core_session(chat_id: int, agent: str, project: Path) -> None:
    data = _load()
    if data.get(str(chat_id), {}).pop(_session_key(agent, project), None) is not None:
        _save(data)


def _usage_key(agent: str, project: Path) -> str:
    return f"{agent}_usage:{project}"


def add_core_usage(
    chat_id: int, agent: str, project: Path, usage: dict[str, float]
) -> dict[str, float]:
    """Add one message's usage to the dialog total and return the total."""
    data = _load()
    chat = data.setdefault(str(chat_id), {})
    total: dict[str, float] = json.loads(chat.get(_usage_key(agent, project), "{}"))
    for name, value in usage.items():
        total[name] = total.get(name, 0) + value
    chat[_usage_key(agent, project)] = json.dumps(total)
    _save(data)
    return total


def clear_core_usage(chat_id: int, agent: str, project: Path) -> None:
    data = _load()
    if data.get(str(chat_id), {}).pop(_usage_key(agent, project), None) is not None:
        _save(data)


def get_core_usage(chat_id: int, agent: str, project: Path) -> dict[str, float]:
    raw = _load().get(str(chat_id), {}).get(_usage_key(agent, project), "{}")
    total: dict[str, float] = json.loads(raw)
    return total
