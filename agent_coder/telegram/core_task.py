"""Claude Code and Codex in Telegram: a thin wrapper over the shared core."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from pathlib import Path

from aiogram import Bot
from aiogram.types import Message

from agent_coder.config import config
from agent_coder.core.adapters.claude import ClaudeAdapter
from agent_coder.core.adapters.codex import CodexAdapter
from agent_coder.core.events import Event
from agent_coder.core.service import Outcome, TaskService
from agent_coder.telegram import executor_state

logger = logging.getLogger(__name__)

_service = TaskService({"claude": ClaudeAdapter(), "codex": CodexAdapter()})
_NAMES = {"claude": "Claude", "codex": "Codex"}
_jobs: dict[int, asyncio.Task[None]] = {}  # one task per chat
_stops: dict[int, asyncio.Event] = {}  # /cancel for the chat's task
_PHASES = {
    "thinking": "думает",
    "reading": "читает файлы",
    "editing": "правит код",
    "running": "запускает команды",
    "searching": "ищет",
    "fixing": "исправляет после тестов",
}


def adapter(agent: str):
    return _service.adapters[agent]


def running(chat_id: int) -> bool:
    job = _jobs.get(chat_id)
    return job is not None and not job.done()


def cancel(chat_id: int) -> bool:
    """Ask the chat's running task to stop. False if nothing is running."""
    stop = _stops.get(chat_id)
    if not running(chat_id) or stop is None:
        return False
    stop.set()
    return True


def _n(value: float) -> str:
    return f"{int(value):,}".replace(",", " ")


def usage_line(total: dict[str, float]) -> str:
    """Dialog totals in one line; Claude and Codex report tokens differently."""
    if not total:
        return ""
    cache = total.get("cache_read_input_tokens", 0) + total.get(
        "cached_input_tokens", 0
    )
    fresh = (
        total.get("input_tokens", 0)
        + total.get("cache_creation_input_tokens", 0)
        - total.get("cached_input_tokens", 0)  # Codex input includes the cache
    )
    line = (
        f"📊 За диалог · Вход {_n(fresh)} · Кэш {_n(cache)}"
        f" · Выход {_n(total.get('output_tokens', 0))}"
    )
    cost = total.get("cost_usd")
    if cost:
        line += " · ≈ " + _usd(cost)
    return line


def _usd(cost: float) -> str:
    """Cents for normal sums; small ones keep one significant digit ($0.004)."""
    if cost >= 0.01:
        return f"${cost:.2f}"
    if cost >= 0.0001:
        return f"${cost:.1g}"
    return "< $0.0001"


def summary(outcome: Outcome, *, restarted: bool = False) -> str:
    """Short report from the core, shown after the agent's own answer."""
    lines: list[str] = []
    if outcome.cancelled:
        lines.append("⏹ Остановлено.")
        if outcome.files:
            shown = ", ".join(outcome.files[:8])
            lines.append(
                f"📝 Не закоммичено, правки остались в проекте ({len(outcome.files)}): "
                + shown
                + (" …" if len(outcome.files) > 8 else "")
            )
        return "\n".join(lines)
    if outcome.error:
        lines.append("⚠️ Ошибка агента: " + outcome.error[:500])
    if restarted:
        lines.append("ℹ️ Прежний диалог недоступен, следующее сообщение начнёт новый.")
    if outcome.files:
        shown = ", ".join(outcome.files[:8]) + (" …" if len(outcome.files) > 8 else "")
        lines.append(f"📝 Изменено файлов: {len(outcome.files)} — {shown}")
        if outcome.checks == "passed":
            lines.append("✅ Тесты прошли")
        elif outcome.checks == "failed":
            lines.append("❌ Тесты падают, коммит не сделан")
        elif not outcome.error:
            lines.append("⚪ Тесты не запускались: " + outcome.checks_output[:200])
        if outcome.commit:
            lines.append("📦 Коммит " + outcome.commit[:7])
        if outcome.push:
            lines.append("⬆️ Отправлено на GitHub")
        if outcome.push_error:
            lines.append("⚠️ Push не прошёл: " + outcome.push_error[:300])
        if outcome.dirty_before:
            lines.append(
                "ℹ️ В коммит вошли и прежние незакоммиченные правки: "
                + ", ".join(outcome.dirty_before[:5])
            )
    return "\n".join(lines)


async def start(bot: Bot, message: Message, prompt: str, agent: str) -> None:
    chat_id = message.chat.id
    if message.chat.type != "private" or chat_id != config.TELEGRAM_USER_ID:
        return
    if not prompt.strip():
        return
    project = executor_state.get_project(chat_id)
    if project is None:
        await message.answer("Сначала выбери проект в меню.")
        return
    job = _jobs.get(chat_id)
    if job is not None and not job.done():
        await message.answer("Агент ещё работает над прошлым сообщением.")
        return
    _stops[chat_id] = asyncio.Event()
    _jobs[chat_id] = asyncio.create_task(_run(bot, chat_id, project, prompt, agent))


async def _run(bot: Bot, chat_id: int, project: Path, prompt: str, agent: str) -> None:
    from agent_coder.telegram.delivery import answer
    from agent_coder.workspace_lock import WorkspaceBusy

    title = f"{_NAMES[agent]} · {project.name}"
    hint = "\n/cancel — остановить"
    status = await bot.send_message(
        chat_id, f"⏳ {title}: начинаю…{hint}", parse_mode=None
    )
    last_at, last_phase = 0.0, ""

    async def emit(event: Event) -> None:
        nonlocal last_at, last_phase
        if event.kind != "activity":
            return
        phase = _PHASES.get(event.text, "работает")
        if event.text == "fixing":
            phase += f" (попытка {event.data.get('attempt')})"
        now = time.monotonic()
        if phase == last_phase or now - last_at < 2:
            return
        last_at, last_phase = now, phase
        with suppress(Exception):
            await status.edit_text(f"⏳ {title}: {phase}…{hint}", parse_mode=None)

    resume_id = executor_state.get_core_session(chat_id, agent, project)
    try:
        outcome = await _service.send(
            project,
            agent,
            prompt,
            resume_id=resume_id,
            model=executor_state.pref(chat_id, f"{agent}_model") or None,
            effort=executor_state.pref(chat_id, f"{agent}_effort") or None,
            verbosity=executor_state.pref(chat_id, f"{agent}_verbosity") or None,
            emit=emit,
            stop=_stops.get(chat_id),
        )
    except WorkspaceBusy:
        await status.edit_text("⛔ Проект занят другой задачей.", parse_mode=None)
        return
    except Exception as exc:
        logger.exception("Agent task failed: %s", agent)
        await status.edit_text(f"⚠️ Не удалось выполнить: {exc}"[:3000], parse_mode=None)
        return

    restarted = bool(outcome.error and resume_id and not outcome.cancelled)
    if restarted:
        executor_state.clear_core_session(chat_id, agent, project)
        executor_state.clear_core_usage(chat_id, agent, project)
        total: dict[str, float] = {}
    else:
        total = executor_state.add_core_usage(chat_id, agent, project, outcome.usage)
    if outcome.session_id and not restarted:
        executor_state.set_core_session(chat_id, agent, project, outcome.session_id)
    with suppress(Exception):
        await status.delete()
    if outcome.reply:
        await answer(bot, chat_id, outcome.reply)
    report = "\n".join(
        part
        for part in (summary(outcome, restarted=restarted), usage_line(total))
        if part
    )
    if report:
        await bot.send_message(chat_id, report, parse_mode=None)
