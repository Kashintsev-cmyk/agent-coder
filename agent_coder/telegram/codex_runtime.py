"""Telegram adapter for the Codex session manager."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from contextlib import suppress
from pathlib import Path

from agent_coder.codex.limits import crossing, windows
from agent_coder.codex.manager import CodexSessionManager
from agent_coder.codex.messages import extract_message
from agent_coder.codex.models import OwnerRef
from agent_coder.codex.reasoning import extract_summary
from agent_coder.codex.task_state import TaskRegistry
from agent_coder.config import config
from agent_coder.log_safety import mask_secrets
from agent_coder.telegram import executor_state

_manager: CodexSessionManager | None = None
_active: dict[tuple[int, str], str] = {}
task_registry = TaskRegistry()
_admitting: dict[tuple[int, str], asyncio.Task[object]] = {}
alerts: set[asyncio.Task[None]] = set()
jobs: set[asyncio.Task[None]] = set()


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
    return (
        any(c == chat_id for c, _ in _active)
        or any(c == chat_id for c, _ in _admitting)
        or bool(jobs)
    )


async def startup(bot=None) -> None:
    global _manager

    if not executor_state.codex_enabled():
        return

    if _manager is not None:
        raise RuntimeError("Codex already initialized")

    binary = os.getenv("TELEGRAM_CODEX_BINARY") or shutil.which("codex")
    if not binary:
        raise RuntimeError("Codex binary not found")

    from agent_coder.codex.profiles import homes

    profiles = homes(os.getenv("TELEGRAM_CODEX_PROFILES", "{}"))
    chat = config.TELEGRAM_USER_ID
    profile = executor_state.pref(chat, "profile", "default")
    from agent_coder.telegram.codex_approval import ask
    from agent_coder.telegram.handlers.shared import _list_projects

    async def approve_request(session, task_id, operation):
        from agent_coder.telegram.codex_bridge import approval_for

        decision = await approval_for(session, operation)
        if decision is not None:
            return decision
        return await ask(bot, session, task_id, operation) if bot else False

    instance = CodexSessionManager(
        config.SESSIONS_DIR / "codex",
        Path(binary),
        [],
        approve=approve_request,
        writable={
            Path(p).resolve()
            for p in os.getenv("TELEGRAM_CODEX_WRITE_WORKSPACES", "").split(os.pathsep)
            if p and Path(p).is_absolute()
        },
        workspace_provider=_list_projects,
        default_write=True,
        protected_paths={
            config.SESSIONS_DIR.resolve(),
            *profiles.values(),
        },
        profiles=profiles,
        profile=profile,
        max_concurrent_tasks=2,
    )
    instance.model = executor_state.pref(chat, "model:" + profile) or None
    await instance.__aenter__()
    _manager = instance
    from agent_coder.telegram.codex_bridge import start

    try:
        await start()
    except (OSError, RuntimeError, TimeoutError):
        logging.getLogger(__name__).warning("Codex Web bridge unavailable")


async def shutdown() -> None:
    global _manager

    instance = _manager
    if instance is not None:
        from agent_coder.telegram.codex_bridge import stop

        await stop()
        for job in list(jobs):
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        for alert in list(alerts):
            alert.cancel()
        await asyncio.gather(*alerts, return_exceptions=True)
        await instance.shutdown()
        _manager = None
        task_registry.clear()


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


async def cancel(chat_id: int, target: str | None = None) -> bool:
    identity = owner(chat_id)
    active = {key: tid for key, tid in _active.items() if key[0] == chat_id}
    pending = {
        key: task
        for key, task in _admitting.items()
        if key[0] == chat_id and not task.done()
    }

    if target:
        # Explicit task IDs retain their original meaning; never use another
        # user's task or guess an ID from a partial match.
        key = next((key for key, tid in active.items() if tid == target), None)
    else:
        selected_id = executor_state.get_codex_session(chat_id)
        selected = (chat_id, selected_id) if selected_id else None
        keys = set(active) | set(pending)
        key = (
            selected
            if selected is not None and selected in keys
            else next(iter(keys))
            if len(keys) == 1
            else None
        )
    if key is None:
        return False

    if key in active:
        await manager().cancel(identity, active[key])
        return True
    task = pending.get(key)
    if task is None:
        return False
    if not task.cancelling():
        task.cancel()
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
    *,
    session_id: str | None = None,
    on_output=None,
    on_reasoning=None,
    on_assistant_text=None,
    on_quota=None,
) -> tuple[str, str]:
    identity = owner(chat_id)
    instance = manager()

    session_id = session_id or executor_state.get_codex_session(chat_id)
    if not session_id:
        raise RuntimeError("Select a Codex session first")
    key = (chat_id, session_id)
    if key in _active or key in _admitting:
        raise RuntimeError("Task already running")
    running = asyncio.current_task()
    if not (running is not None):
        raise RuntimeError("Current task unavailable")
    _admitting[key] = running
    handle = None
    snapshot = None
    admission_cancel = asyncio.Event()

    try:
        admission = asyncio.create_task(
            instance.submit(
                identity,
                session_id,
                prompt,
                request_id=request_id,
                admission_cancel=admission_cancel,
                on_quota=on_quota,
            )
        )
        try:
            handle = await asyncio.shield(admission)
        except asyncio.CancelledError:
            admission_cancel.set()
            while not admission.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(admission)
            if not admission.cancelled():
                handle = admission.result()
            raise
        _active[key] = handle.id
        try:
            snapshot = task_registry.start(
                chat_id,
                getattr(instance, "profile", "default"),
                session_id,
                handle.id,
                request_id,
                prompt,
            )
        except (ValueError, RuntimeError):
            logging.getLogger(__name__).warning("Codex task snapshot unavailable")
        _admitting.pop(key, None)
        if monitor:
            monitor.task_id = handle.id

        chunks: list[str] = []
        remaining = 1024 * 1024
        last_snapshot = 0.0
        seen_messages: set[str] = set()
        async for event in handle.events():
            if monitor:
                if event["method"] == "account/rateLimits/updated":
                    with suppress(OSError, ValueError, TypeError):
                        report_limits(chat_id, event["params"], monitor.bot)
                    continue
                monitor.observe(event)
            summary = extract_summary(event)
            if summary and snapshot is not None:
                snapshot.reasoning(summary)
            if on_reasoning is not None and summary:
                try:
                    await on_reasoning(summary)
                except Exception:
                    logging.getLogger(__name__).warning("Codex summary callback failed")
            message = extract_message(event)
            if message is not None and message.item_id not in seen_messages:
                seen_messages.add(message.item_id)
                if message.phase == "commentary":
                    if snapshot is not None:
                        snapshot.assistant(message.text)
                    if on_assistant_text is not None:
                        try:
                            await on_assistant_text(message.text)
                        except Exception:
                            logging.getLogger(__name__).warning(
                                "Codex assistant callback failed"
                            )
                elif remaining:
                    part = ("\\n\\n" if chunks else "") + message.text
                    chunks.append(part[:remaining])
                    remaining -= len(chunks[-1])
                    if snapshot is not None:
                        snapshot.update_output("".join(chunks))
                    if on_output is not None:
                        on_output("".join(chunks))

            delta = extract_delta(event)
            params = event.get("params")
            if isinstance(params, dict) and params.get("itemId"):
                delta = ""
            if delta and remaining:
                chunks.append(delta[:remaining])
                remaining -= len(chunks[-1])
                now = time.monotonic()
                if now - last_snapshot >= 0.3:
                    if snapshot is not None:
                        snapshot.update_output("".join(chunks))
                    if on_output is not None:
                        on_output("".join(chunks))
                    last_snapshot = now

        result = await handle.wait()
        text = mask_secrets("".join(chunks))
        if not remaining:
            text += "\n[Ответ ограничен 1 Ми символов]"
        from agent_coder.telegram.codex_bridge import record_turn

        await record_turn(
            chat_id,
            getattr(instance, "profile", "default"),
            session_id,
            request_id,
            prompt,
            text,
        )
        if snapshot is not None:
            snapshot.finish(result.status.value, text)
        return text, result.status.value

    except (Exception, asyncio.CancelledError):
        if handle is not None:
            cleanup = asyncio.create_task(instance.cancel(identity, handle.id))
            while not cleanup.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            cleanup.result()
        raise

    finally:
        if snapshot is not None and not snapshot.finished:
            snapshot.finish("unknown", snapshot.output)
        _admitting.pop(key, None)
        _active.pop(key, None)


def report_limits(chat: int, data: dict, bot=None) -> str:

    from agent_coder.telegram.codex_monitor import deliver

    owner(chat)
    lines = []
    notices = []
    changes = {}
    profile = executor_state.pref(chat, "profile", "default")
    for label, (remaining, reset) in windows(data).items():
        key = f"quota:{profile}:{label}"
        before = int(executor_state.pref(chat, key, "101"))
        line = f"{label} · {remaining}% · сброс {reset}"
        lines.append(line)
        title = crossing(before, remaining)
        if title:
            notices.append(f"{title} · {profile} · {line}")
        if before != remaining:
            changes[key] = str(remaining)
    if changes:
        executor_state.update(chat, **changes)
    if bot and notices:

        async def send() -> None:
            with suppress(Exception):
                await deliver(
                    bot.send_message, chat, "\n".join(notices)[:3900], parse_mode=None
                )

        alert = asyncio.create_task(send())
        alerts.add(alert)
        alert.add_done_callback(alerts.discard)
    return "\n".join(notices + lines)[:3000] or "Данные лимитов недоступны"
