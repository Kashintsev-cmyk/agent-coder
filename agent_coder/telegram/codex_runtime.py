"""Telegram adapter for the read-only Codex session manager."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from agent_coder.codex.manager import CodexSessionManager
from agent_coder.codex.models import OwnerRef
from agent_coder.config import config
from agent_coder.log_safety import mask_secrets
from agent_coder.telegram import executor_state

_manager: CodexSessionManager | None = None
_active: dict[int, str] = {}
_busy: set[int] = set()


def owner(chat_id: int) -> OwnerRef:
    if chat_id != config.TELEGRAM_USER_ID:
        raise PermissionError("Private authorized chat required")
    return OwnerRef("telegram", str(chat_id), str(chat_id))


def available() -> bool:
    return executor_state.codex_enabled() and _manager is not None


def manager() -> CodexSessionManager:
    if _manager is None or not available():
        raise RuntimeError("Codex unavailable")
    return _manager


def busy(chat_id: int) -> bool:
    return chat_id in _busy


async def startup(workspaces: list[Path]) -> None:
    global _manager

    if not executor_state.codex_enabled():
        return

    if _manager is not None:
        raise RuntimeError("Codex already initialized")

    binary = os.environ.get("TELEGRAM_CODEX_BINARY") or shutil.which("codex")
    if not binary:
        raise RuntimeError("Codex binary not found")

    instance = CodexSessionManager(
        config.SESSIONS_DIR / "codex",
        Path(binary),
        workspaces,
        max_concurrent_tasks=2,
    )
    await instance.__aenter__()
    _manager = instance


async def shutdown() -> None:
    global _manager

    instance = _manager
    if instance is not None:
        await instance.shutdown()
        _manager = None


async def select_session(chat_id: int, workspace: Path) -> str:
    identity = owner(chat_id)
    instance = manager()

    if busy(chat_id):
        raise RuntimeError("Task already running")

    for existing in await instance.list_sessions(identity):
        if existing.workspace == workspace.resolve():
            executor_state.set_codex_session(chat_id, existing.id)
            return existing.id
    session = await instance.create_session(identity, workspace)
    executor_state.set_codex_session(chat_id, session.id)
    return session.id


async def cancel(chat_id: int) -> bool:
    identity = owner(chat_id)
    task_id = _active.get(chat_id)

    if task_id is None:
        return False

    await manager().cancel(identity, task_id)
    return True


def extract_delta(event: dict) -> str:
    if event.get("method") != "item/agentMessage/delta":
        return ""

    params = event.get("params")
    if not isinstance(params, dict):
        return ""

    delta = params.get("delta")
    return delta if isinstance(delta, str) else ""


async def execute(
    chat_id: int,
    prompt: str,
    request_id: str,
    monitor=None,
) -> tuple[str, str]:
    identity = owner(chat_id)
    instance = manager()

    if chat_id in _busy:
        raise RuntimeError("Task already running")

    session_id = executor_state.get_codex_session(chat_id)
    if not session_id:
        raise RuntimeError("Select a Codex session first")

    _busy.add(chat_id)
    handle = None

    try:
        admission = asyncio.create_task(
            instance.submit(identity, session_id, prompt, request_id=request_id)
        )
        try:
            handle = await asyncio.shield(admission)
        except asyncio.CancelledError:
            handle = await admission
            raise
        _active[chat_id] = handle.id
        if monitor:
            monitor.task_id = handle.id

        chunks: list[str] = []
        remaining = 1024 * 1024
        async for event in handle.events():
            if monitor:
                monitor.observe(event)
            delta = extract_delta(event)
            if delta and remaining:
                chunks.append(delta[:remaining])
                remaining -= len(chunks[-1])

        result = await handle.wait()
        text = mask_secrets("".join(chunks))
        if not remaining:
            text += "\n[Ответ ограничен 1 Ми символов]"
        return text, result.status.value

    except asyncio.CancelledError:
        if handle is not None:
            await instance.cancel(identity, handle.id)
        raise

    finally:
        _active.pop(chat_id, None)
        _busy.discard(chat_id)
