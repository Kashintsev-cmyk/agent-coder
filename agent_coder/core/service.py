"""Task service: user message -> agent -> changes -> checks -> auto-fix -> commit.

Interfaces call `send()` for every chat message. The agent session continues
through `resume_id`, so the work feels like one conversation.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from agent_coder import isolated_tests
from agent_coder.core import changes as git_changes
from agent_coder.core.adapters.base import AgentAdapter, RunRequest
from agent_coder.core.events import Event
from agent_coder.core.sandbox import sandbox_argv
from agent_coder.git import operations as git_operations
from agent_coder.log_safety import mask_secrets
from agent_coder.workspace_lock import WorkspaceLease, hold, kill, spawn

CheckStatus = Literal["passed", "failed", "not_run"]
Emit = Callable[[Event], Awaitable[None]]
AgentResult = tuple[str | None, str, str | None]  # session, reply, error
Runner = Callable[
    [AgentAdapter, RunRequest, WorkspaceLease, Emit | None, float],
    Awaitable[AgentResult],
]
Checks = Callable[[Path, WorkspaceLease], Awaitable[tuple[CheckStatus, str]]]
Pusher = Callable[[Path, WorkspaceLease], Awaitable[str]]

_LINE_LIMIT = 16 * 1024 * 1024
_FIX_PROMPT = (
    "Проверки (pytest) не прошли. Исправь код, чтобы они проходили. "
    "Тесты меняй, только если ошибка в самом тесте. Вывод проверок:\n"
    "```\n{output}\n```"
)


@dataclass(frozen=True)
class Policy:
    """The only place with task rules. Same for every agent."""

    max_fix_attempts: int = 2
    timeout_s: float = 1800
    auto_commit: bool = True
    auto_push: bool = True


@dataclass
class Outcome:
    session_id: str | None
    reply: str
    files: list[str] = field(default_factory=list)
    checks: CheckStatus = "not_run"
    checks_output: str = ""
    commit: str | None = None
    push: str | None = None
    push_error: str | None = None
    error: str | None = None
    cancelled: bool = False  # stopped by the user; the dialog itself stays
    dirty_before: list[str] = field(default_factory=list)
    usage: dict[str, float] = field(default_factory=dict)  # summed over runs


async def run_agent(
    adapter: AgentAdapter,
    request: RunRequest,
    lease: WorkspaceLease,
    emit: Emit | None,
    timeout_s: float,
) -> AgentResult:
    """Run one agent turn inside the sandbox and stream its events."""
    command = adapter.command(request)
    argv = sandbox_argv(request.workspace, command.state_dir, command.argv)
    proc = await spawn(
        *argv,
        lease=lease,
        env=command.env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=_LINE_LIMIT,
    )
    assert proc.stdin and proc.stdout and proc.stderr  # nosec B101
    stderr = asyncio.create_task(proc.stderr.read())
    session, reply, error, finished = request.resume_id, "", None, False
    last_message = ""
    try:
        async with asyncio.timeout(timeout_s):
            proc.stdin.write(command.stdin.encode())
            await proc.stdin.drain()
            proc.stdin.close()
            async for raw in proc.stdout:
                for event in adapter.parse(raw.decode("utf-8", "replace")):
                    if event.data.get("session_id"):
                        session = str(event.data["session_id"])
                    if event.kind == "message":
                        last_message = event.text
                    if event.kind == "done":
                        # Codex sends the answer before `done`; Claude inside it.
                        finished, reply = True, event.text or last_message
                    elif event.kind == "error":
                        finished, error = True, event.text
                    if emit is not None:
                        await emit(event)
            await proc.wait()
    except TimeoutError:
        error = "Превышено время задачи"
    finally:
        if proc.returncode is None:
            kill(proc)
            await proc.wait()
    details = (await stderr).decode("utf-8", "replace").strip()
    if not finished and error is None:
        error = "Агент завершился без результата"
        if details:
            error += ": " + details[-500:]
    return session, reply, error


async def default_checks(
    workspace: Path, lease: WorkspaceLease
) -> tuple[CheckStatus, str]:
    try:
        isolated_tests.validate_workspace(workspace)
    except (ValueError, OSError, RuntimeError) as exc:
        return "not_run", str(exc)
    if not (workspace / "tests").is_dir():
        return "not_run", "В проекте нет папки tests"
    ok, output = await isolated_tests.run_suite(workspace, lease, "pytest")
    return ("passed" if ok else "failed"), output[-4000:]


async def default_push(workspace: Path, lease: WorkspaceLease) -> str:
    """Preview then push the confirmed state: the existing safe GitHub push."""
    token, _ = await git_operations.operation(workspace, lease, "push", [])
    _, result = await git_operations.operation(
        workspace, lease, "push", [], expected=token
    )
    return result


_STOPPED = "Остановлено пользователем"


async def _stoppable(
    work: Awaitable[AgentResult], stop: asyncio.Event | None
) -> AgentResult | None:
    """Await the agent run; None if `stop` came first (the run is cancelled).

    Cancelling the run kills its sandboxed process group (see `run_agent`).
    The run is also cancelled if the caller itself is cancelled.
    """
    job = asyncio.ensure_future(work)
    if stop is None:
        return await job
    waiter = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({job, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
        if not job.done():
            job.cancel()
            with suppress(asyncio.CancelledError):
                await job
    return None if job.cancelled() else job.result()


def _clip(text: str, limit: int) -> str:
    text = mask_secrets(text.strip())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _commit_message(agent: str, message: str, files: list[str], reply: str) -> str:
    """Subject names the changed files: in chat mode the user's message is
    often a remark ("да, давай"), not a description. Request and the agent's
    summary go to the body. The whole message stays under 2000 characters."""
    names = [Path(name).name for name in files[:3]]
    rest = len(files) - len(names)
    subject = ", ".join(names) + (f" и ещё {rest}" if rest else "")
    lines = [f"agent({agent}): {_clip(subject, 90) or 'изменения'}"]
    if request := _clip(" ".join(message.split()), 700):
        lines += ["", "Запрос:", request]
    if summary := _clip(reply, 900):
        lines += ["", "Итог агента:", summary]
    return "\n".join(lines)


class TaskService:
    def __init__(
        self,
        adapters: Mapping[str, AgentAdapter],
        policy: Policy | None = None,
        *,
        runner: Runner = run_agent,
        checks: Checks = default_checks,
        push: Pusher = default_push,
    ):
        self.adapters = adapters
        self.policy = policy or Policy()
        self._runner = runner
        self._checks = checks
        self._push = push

    async def send(
        self,
        workspace: Path,
        agent: str,
        message: str,
        *,
        resume_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        verbosity: str | None = None,
        emit: Emit | None = None,
        stop: asyncio.Event | None = None,
    ) -> Outcome:
        """`stop` ends the task early: the agent run is killed, nothing is
        committed, and edits made so far stay in the working tree."""
        adapter = self.adapters[agent]
        key = uuid.uuid4().hex
        usage: dict[str, float] = {}

        async def track(event: Event) -> None:
            if event.kind == "usage":
                for name, value in event.data.items():
                    if isinstance(value, int | float):
                        usage[name] = usage.get(name, 0) + value
            if emit is not None:
                await emit(event)

        async with hold(workspace) as lease:
            base, _ = await git_changes.take_snapshot(workspace, lease, f"{key}-base")
            prompt, session, attempt = message, resume_id, 0
            while True:
                request = RunRequest(
                    workspace, prompt, session, model, effort, verbosity
                )
                result = await _stoppable(
                    self._runner(adapter, request, lease, track, self.policy.timeout_s),
                    stop,
                )
                stopped = result is None
                if result is not None:
                    session, reply, error = result
                else:
                    reply, error = "", _STOPPED
                after, skipped = await git_changes.take_snapshot(
                    workspace, lease, f"{key}-after{attempt}", base=base
                )
                diff = await git_changes.describe(
                    workspace, lease, base, after, skipped
                )
                outcome = Outcome(
                    session, reply, diff.files, error=error, cancelled=stopped,
                    dirty_before=diff.dirty_before, usage=usage,
                )  # fmt: skip
                if error or not diff.files:
                    return outcome
                status, output = await self._checks(workspace, lease)
                outcome.checks, outcome.checks_output = status, output
                if stop is not None and stop.is_set():
                    # Checks are not interrupted; the result is just not kept.
                    outcome.error, outcome.cancelled = _STOPPED, True
                    return outcome
                if status == "failed" and attempt < self.policy.max_fix_attempts:
                    attempt += 1
                    prompt = _FIX_PROMPT.format(output=output)
                    if emit is not None:
                        await emit(Event("activity", "fixing", {"attempt": attempt}))
                    continue
                if status != "failed" and self.policy.auto_commit:
                    outcome.commit = await git_changes.commit(
                        workspace,
                        lease,
                        base,
                        after,
                        _commit_message(agent, message, outcome.files, outcome.reply),
                    )
                if outcome.commit and self.policy.auto_push:
                    try:
                        outcome.push = await self._push(workspace, lease)
                    except (ValueError, RuntimeError, OSError) as exc:
                        # The commit stays; only the push is reported as failed.
                        outcome.push_error = str(exc)
                return outcome
