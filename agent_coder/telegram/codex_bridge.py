"""Single-owner Web adapter in the Telegram process, sharing the Codex manager."""

import asyncio
import logging
import os
import secrets
import sqlite3
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_coder.codex.history import History, public_text, stream_snapshot
from agent_coder.codex.limits import quota_message
from agent_coder.codex.local_rpc import LocalServer, RpcError
from agent_coder.config import config
from agent_coder.log_safety import mask_secrets
from agent_coder.web_auth import verify_csrf, verify_session
from agent_coder.workspace_lock import acquire

READ_OPS = {"sessions", "detail", "events", "models"}
MAX_JOBS = 32
RUNTIME_TASK_PREFIX = "cx:runtime:"
_bridge = None


def socket_path() -> Path:
    return config.SESSIONS_DIR.resolve() / "codex" / "rpc" / "web.sock"


def history_store() -> History:
    return History(
        config.SESSIONS_DIR.resolve() / "codex" / "history" / "display.sqlite3"
    )


def safe(text: Any, size: int = 24000) -> str:
    return mask_secrets(str(text))[:size]


@dataclass
class Job:
    id: str
    session_id: str
    kind: str
    status: str = "running"
    output: str = ""
    prompt: str = ""
    events: deque = field(default_factory=lambda: deque(maxlen=32))
    sequence: int = 0
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    task: asyncio.Task | None = None

    def update_output(self, text):
        self.output = stream_snapshot(text)

    async def emit_assistant(self, text: str) -> None:
        self.emit("assistant", text=public_text(text))

    async def emit_reasoning(self, text: str) -> None:
        self.emit("reasoning", text=public_text(text))

    def emit(self, kind, **kwargs):
        self.sequence += 1
        self.events.append({"id": self.sequence, "type": kind, **kwargs})


class Bridge:
    def __init__(self):
        self.secret = os.getenv("WEB_SESSION_SECRET", "").strip()
        self.server = LocalServer(socket_path(), self.dispatch)
        self.jobs: OrderedDict[str, Job] = OrderedDict()
        self.active: dict[str, Job] = {}
        self.confirmations: dict[str, tuple] = {}
        self.admission = asyncio.Lock()

    async def dispatch(self, data):
        op = data.get("op")
        if not isinstance(op, str):
            raise RpcError("Invalid operation", 400)
        cookie = data.get("cookie")
        csrf = data.get("csrf")
        if not self.secret or not isinstance(cookie, str) or len(cookie) > 4096:
            raise RpcError("Unauthorized", 401)
        user = verify_session(self.secret, cookie)
        if not user or user != config.TELEGRAM_USER_ID:
            raise RpcError("Unauthorized owner", 403)
        if op not in READ_OPS and (
            not isinstance(csrf, str) or not verify_csrf(self.secret, cookie, csrf)
        ):
            raise RpcError("CSRF", 403)
        from agent_coder.telegram import codex_runtime as rt

        if not rt.available():
            raise RpcError("Codex unavailable")
        try:
            if op in {"create", "write", "task", "preview", "confirm", "settings"}:
                async with self.admission:
                    return await self.action(rt, user, op, data)
            return await self.action(rt, user, op, data)
        except RpcError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise RpcError(safe(exc, 500), 409) from None

    async def codex_session(self, rt, user, sid):
        mgr = rt.manager()
        if not isinstance(sid, str) or not sid.startswith("cx:"):
            raise RpcError("Invalid session", 400)
        session = await mgr.get_session(rt.owner(user), sid[3:])
        if not mgr.session_available(session, set(mgr.workspaces)):
            raise RpcError("Workspace unavailable", 409)
        return session

    def active_job(self, sid):
        return next(
            (
                job
                for job in reversed(self.jobs.values())
                if job.session_id == sid
                and job.kind == "task"
                and job.task is not None
                and not job.task.done()
                and job.status in {"running", "waiting_approval"}
            ),
            None,
        )

    def runtime_snapshot(self, session):
        from agent_coder.telegram import codex_runtime as rt

        return rt.task_registry.active(
            config.TELEGRAM_USER_ID,
            session.profile_id,
            session.id,
        )

    async def session_json(self, mgr, session, *, include_history_revision=True):
        from agent_coder.workspace_env import network_allowed

        effective = await mgr.effective_model_settings(session.owner, session)

        history_revision = None
        if include_history_revision:
            try:
                history_revision = await asyncio.to_thread(
                    history_store().revision,
                    str(config.TELEGRAM_USER_ID),
                    session.profile_id,
                    session.id,
                )
            except (OSError, sqlite3.Error, ValueError):
                logging.getLogger(__name__).warning(
                    "Codex history revision unavailable"
                )

        active = self.active_job("cx:" + session.id)
        snapshot = None if active else self.runtime_snapshot(session)

        def settings_json(settings):
            if settings is None:
                return None
            return {"model": settings.model, "effort": settings.effort}

        return {
            "id": "cx:" + session.id,
            "executor": "codex",
            "workspace": str(session.workspace),
            "project": session.workspace.name,
            "title": session.workspace.name + " · " + session.id[:8],
            "created_at": session.created_at.timestamp(),
            "model": effective.model or "CLI",
            "reasoning_effort": effective.effort,
            "revision": session.revision,
            "history_revision": history_revision,
            "effective_model_settings": settings_json(effective),
            "model_settings": settings_json(session.model_settings),
            "next_model_settings": settings_json(session.next_model_settings),
            "model_inherited": session.model_settings is None,
            "profile": session.profile_id,
            "status": session.status.value,
            "write": mgr.writing(session.id),
            "network": network_allowed(
                session.workspace,
                mgr.writing(session.id) and mgr.can_write(session.workspace),
            ),
            "can_write": mgr.can_write(session.workspace),
            "active_task_id": (
                active.id
                if active
                else RUNTIME_TASK_PREFIX + snapshot.task_id
                if snapshot
                else None
            ),
        }

    async def selection(self, rt, user, sid, *, write):
        from agent_coder.agent.session import Session
        from agent_coder.telegram.git_operations import Selection, write_allowed

        if not isinstance(sid, str):
            raise RpcError("Invalid session", 400)
        if sid.startswith("cx:"):
            session = await self.codex_session(rt, user, sid)
            if write and (
                session.status.value != "ready"
                or not rt.manager().writing(session.id)
                or not rt.manager().can_write(session.workspace)
            ):
                raise RpcError("Workspace-write unavailable", 409)
            executor = "codex"
        else:
            session = next(
                (s for s in Session.list_all(chat_id=user) if s.id == sid), None
            )
            if session is None or session.chat_id != user:
                raise RpcError("Session not found", 404)
            executor = "agent"
        path = Path(session.workspace).resolve(strict=True)
        if path not in rt.manager().workspaces or (write and not write_allowed(path)):
            raise RpcError("Workspace not allowed", 403)
        return Selection(executor, session.id, path)

    def idle(self, rt, user):
        from agent_coder.telegram.control_menu import agent_running

        if rt.busy(user) or agent_running(user):
            raise RpcError("Сначала заверши текущую задачу", 409)

    def new_job(self, rt, sid, kind, worker, *, prompt=""):
        while len(self.jobs) >= MAX_JOBS:
            old = next(
                (key for key, job in self.jobs.items() if job.task and job.task.done()),
                None,
            )
            if old is None:
                raise RpcError("Слишком много активных задач", 409)
            del self.jobs[old]

        job = Job("cx:" + secrets.token_urlsafe(16), sid, kind)
        job.prompt = public_text(prompt, 8000)
        self.jobs[job.id] = job

        async def run():
            try:
                await worker(job)
                if job.status in {"running", "waiting_approval"}:
                    job.status = "complete"
            except asyncio.CancelledError:
                job.status = "cancelled"
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                job.status = "error"
                job.emit("error", text=safe(exc, 1000))
            except Exception:
                job.status = "error"
                job.emit("error", text="Operation failed")
            finally:
                for future in job.pending.values():
                    if not future.done():
                        future.cancel()
                job.pending.clear()

        task = asyncio.create_task(run())
        job.task = task
        rt.jobs.add(task)
        task.add_done_callback(rt.jobs.discard)
        return {"task_id": job.id, "status": job.status}

    async def action(self, rt, user, op, data):
        mgr = rt.manager()
        owner = rt.owner(user)
        sid = data.get("session_id")
        if op == "models":
            catalog = await mgr.read_models()
            return {
                "profile": mgr.profile,
                "live": catalog.live,
                "choices": [
                    {
                        "model": choice.model,
                        "efforts": list(choice.efforts),
                        "default_effort": choice.default_effort,
                        "is_default": choice.is_default,
                    }
                    for choice in catalog.choices
                ],
            }
        if op == "settings":
            from agent_coder.codex.model_settings import ModelSettings

            self.idle(rt, user)
            session = await self.codex_session(rt, user, sid)
            profile = data.get("profile")
            action = data.get("action")

            if profile != session.profile_id or profile != mgr.profile:
                raise RpcError("Profile changed", 409)

            revision = data.get("expected_revision")
            expected = data.get("expected_settings")

            if type(revision) is not int or revision < 0:
                raise RpcError("Invalid expected revision", 400)
            if not isinstance(expected, dict) or set(expected) != {"model", "effort"}:
                raise RpcError("Invalid expected settings", 400)

            try:
                expected_settings = ModelSettings(expected["model"], expected["effort"])
            except ValueError as exc:
                raise RpcError("Invalid expected settings", 400) from exc

            if action == "once":
                await mgr.set_next_effort(
                    owner,
                    session.id,
                    data.get("effort"),
                    profile=profile,
                    expected_revision=revision,
                    expected_settings=expected_settings,
                )
            else:
                if action == "inherit":
                    settings = None
                elif action == "auto":
                    settings = ModelSettings()
                elif action == "set":
                    model = data.get("model")
                    if not isinstance(model, str) or not model:
                        raise RpcError("Invalid model", 400)
                    settings = ModelSettings(model, data.get("effort"))
                else:
                    raise RpcError("Invalid settings action", 400)

                await mgr.set_model_settings(
                    owner,
                    settings,
                    profile=profile,
                    session_id=session.id,
                    expected_revision=revision,
                    expected_settings=expected_settings,
                )

            return await self.session_json(
                mgr, await mgr.get_session(owner, session.id)
            )
        if op == "sessions":
            sessions = await mgr.list_sessions(owner)
            return [
                await self.session_json(mgr, s)
                for s in sessions
                if mgr.session_available(s, set(mgr.workspaces))
            ]
        if op == "create":
            self.idle(rt, user)
            project = data.get("project")
            if not isinstance(project, str) or not project:
                raise RpcError("Invalid project", 400)
            path = Path(project).resolve(strict=True)
            session = await mgr.create_session(owner, path)
            return await self.session_json(mgr, session)
        if op == "detail":
            session = await self.codex_session(rt, user, sid)
            active = self.active_job(sid)
            snapshot = None if active else self.runtime_snapshot(session)
            active_request = (
                active.id if active else snapshot.request_id if snapshot else None
            )
            try:
                messages, history_revision = await asyncio.to_thread(
                    history_store().read_with_revision,
                    str(user),
                    session.profile_id,
                    session.id,
                    active_request,
                    include_ids=True,
                )
                history_error = False
            except (OSError, sqlite3.Error, ValueError):
                logging.getLogger(__name__).warning("Codex display history unavailable")
                messages = []
                history_revision = None
                history_error = True

            session_data = await self.session_json(
                mgr, session, include_history_revision=False
            )
            session_data["history_revision"] = history_revision

            active_task = (
                {"id": active.id, "prompt": active.prompt, "request_id": active.id}
                if active
                else {
                    "id": RUNTIME_TASK_PREFIX + snapshot.task_id,
                    "prompt": snapshot.prompt,
                    "request_id": snapshot.request_id,
                }
                if snapshot
                else None
            )
            session_data["active_task_id"] = active_task["id"] if active_task else None

            return {
                "session": session_data,
                "messages": messages,
                "history_error": history_error,
                "active_task": active_task,
                "diff": "",
            }
        if op == "write":
            self.idle(rt, user)
            session = await self.codex_session(rt, user, sid)
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise RpcError("Invalid access mode", 400)
            await mgr.set_write(owner, session.id, enabled)
            return await self.session_json(
                mgr, await mgr.get_session(owner, session.id)
            )
        if op == "task":
            self.idle(rt, user)
            session = await self.codex_session(rt, user, sid)
            prompt = data.get("prompt")
            if (
                session.status.value != "ready"
                or not isinstance(prompt, str)
                or not prompt.strip()
                or len(prompt) > 12000
            ):
                raise RpcError("Invalid prompt or session", 400)

            from agent_coder import turnkey as tk

            decision = tk.route(prompt, session.workspace)
            if decision.mode != "direct":

                async def turnkey_worker(job):
                    await self.turnkey(rt, user, session, prompt, decision, job)

                return self.new_job(rt, sid, "task", turnkey_worker, prompt=prompt)

            async def worker(job):
                if decision.notice:
                    job.emit("status", text=decision.notice)
                path = session.workspace
                before = (
                    await asyncio.to_thread(tk.commits_ahead, path)
                    if tk.tracks_push(path)
                    else None
                )
                self.active[session.id] = job
                try:
                    text, status = await rt.execute(
                        user,
                        prompt,
                        job.id,
                        session_id=session.id,
                        on_output=job.update_output,
                        on_reasoning=job.emit_reasoning,
                        on_assistant_text=job.emit_assistant,
                        on_quota=lambda decision: job.emit(
                            "status", text=quota_message(decision)
                        ),
                    )
                    job.output = public_text(text)
                finally:
                    self.active.pop(session.id, None)
                if before is not None:
                    after = await asyncio.to_thread(tk.commits_ahead, path)
                    offer = tk.push_offer(path, before, after)
                    if offer is not None:
                        job.emit("turnkey_report", **tk.to_json(offer))
                job.status = "complete" if status == "completed" else status

            return self.new_job(rt, sid, "task", worker, prompt=prompt)
        if op in {"events", "approval", "cancel"}:
            task_id = data.get("task_id")
            if not isinstance(task_id, str):
                raise RpcError("Invalid task", 400)
            if task_id.startswith(RUNTIME_TASK_PREFIX):
                snapshot = rt.task_registry.get(
                    user, task_id[len(RUNTIME_TASK_PREFIX) :]
                )
                if snapshot is None or snapshot.profile != mgr.profile:
                    raise RpcError("Task not found", 404)

                session = await self.codex_session(
                    rt, user, "cx:" + snapshot.session_id
                )
                if session.profile_id != snapshot.profile:
                    raise RpcError("Task not found", 404)

                if op == "events":
                    after = data.get("after", 0)
                    if type(after) is not int or after < 0:
                        raise RpcError("Invalid cursor", 400)
                    return snapshot.read(after)

                if op == "cancel":
                    if snapshot.finished or not await rt.cancel(user, snapshot.task_id):
                        raise RpcError("Task cannot be cancelled", 409)
                    return {"ok": True}

                raise RpcError("Approval belongs to the originating interface", 409)

            job = self.jobs.get(task_id)
            if job is None:
                raise RpcError("Task not found", 404)
            if op == "events":
                after = data.get("after", 0)
                if not isinstance(after, int) or after < 0:
                    raise RpcError("Invalid cursor", 400)
                return {
                    "status": job.status,
                    "output": job.output if job.kind == "task" else None,
                    "pending_approvals": list(job.pending),
                    "events": [event for event in job.events if event["id"] > after],
                }
            if op == "cancel":
                if job.kind != "task" or job.task is None or job.task.done():
                    raise RpcError("Task cannot be cancelled", 409)
                job.task.cancel()
                return {"ok": True}
            request_id = data.get("request_id")
            if not isinstance(request_id, str):
                raise RpcError("Invalid approval", 400)
            future = job.pending.get(request_id)
            approve = data.get("approve")
            if future is None or future.done() or not isinstance(approve, bool):
                raise RpcError("Approval expired", 404)
            future.set_result(approve)
            return {"ok": True}
        if op == "preview":
            return await self.preview(rt, user, sid, data)
        if op == "confirm":
            return await self.confirm(rt, user, data.get("token"))
        raise RpcError("Unknown operation", 400)

    async def turnkey(self, rt, user, session, prompt, decision, job):
        """«Под ключ» для Codex в вебе: тот же конвейер ядра, что и в Telegram."""
        from agent_coder import turnkey as tk

        mgr = rt.manager()
        owner = rt.owner(user)

        class Ui:
            async def status(self, text):
                job.emit("status", text=safe(text, 2000))

        async def open_turn(prepared, new):
            target = session
            if new:
                if prepared.clone not in mgr.workspaces or not mgr.can_write(
                    prepared.clone
                ):
                    raise RuntimeError("Копия не разрешена Codex")
                target = await mgr.create_session(owner, prepared.clone)
            if not mgr.writing(target.id):
                await mgr.set_write(owner, target.id, True)

            async def turn(text, attempt):
                self.active[target.id] = job
                try:
                    out, status = await rt.execute(
                        user,
                        text,
                        f"{job.id}-{attempt}",
                        session_id=target.id,
                        on_output=job.update_output,
                        on_reasoning=job.emit_reasoning,
                        on_assistant_text=job.emit_assistant,
                        on_quota=lambda decision: job.emit(
                            "status", text=quota_message(decision)
                        ),
                    )
                    job.output = public_text(out)
                finally:
                    self.active.pop(target.id, None)
                if status != "completed":
                    raise RuntimeError(f"Codex: {status}")

            return turn

        reply = await tk.run(
            prompt, decision, source=session.workspace, ui=Ui(), open_turn=open_turn
        )
        job.emit("turnkey_report", **tk.to_json(reply))
        job.emit("complete", turnkey=True, summary="", completed=True)

    async def preview(self, rt, user, sid, data):
        from agent_coder.codex.changes import inspect_git
        from agent_coder.telegram.git_operations import check_target, run_operation

        kind = data.get("kind")
        args = data.get("args")
        if (
            not isinstance(kind, str)
            or kind
            not in {
                "status",
                "diff",
                "stage",
                "commit",
                "push",
                "worktree",
                "bootstrap",
            }
            or not isinstance(args, list)
            or len(args) > 50
            or any(not isinstance(arg, str) or len(arg) > 1024 for arg in args)
        ):
            raise RpcError("Invalid project operation", 400)

        reading = kind in {"status", "diff"}
        self.idle(rt, user)
        session = await self.selection(rt, user, sid, write=not reading)
        lease = await acquire(session.workspace)
        try:
            if reading:
                result = await inspect_git(
                    session.workspace, lease, diff=kind == "diff"
                )
                return {"preview": safe(result, 48000)}
            check_target(session, kind, args)
            fingerprint, result = await run_operation(session, lease, kind, args)
        finally:
            lease.release()

        if len(result) > 4000:
            raise RpcError("Preview too large", 413)
        now = time.monotonic()
        self.confirmations = {
            token: value
            for token, value in self.confirmations.items()
            if value[0] > now
        }
        if len(self.confirmations) >= 32:
            raise RpcError("Too many pending confirmations", 409)
        token = secrets.token_urlsafe(24)
        self.confirmations[token] = (now + 180, sid, session, kind, args, fingerprint)
        return {"preview": safe(result, 4000), "token": token}

    async def confirm(self, rt, user, token):
        from agent_coder.telegram.git_operations import check_target, run_operation

        self.idle(rt, user)
        if not isinstance(token, str):
            raise RpcError("Invalid confirmation", 400)
        record = self.confirmations.pop(token, None)
        if record is None or record[0] < time.monotonic():
            raise RpcError("Confirmation expired", 409)
        _, sid, session, kind, args, fingerprint = record
        if await self.selection(rt, user, sid, write=True) != session:
            raise RpcError("Session changed", 409)

        async def worker(job):
            lease = await acquire(session.workspace)
            try:
                if await self.selection(rt, user, sid, write=True) != session:
                    raise RpcError("Session changed", 409)
                check_target(session, kind, args)
                _, result = await run_operation(
                    session, lease, kind, args, expected=fingerprint
                )
                job.emit("tool_result", tool=kind, result=safe(result))
            finally:
                lease.release()

        return self.new_job(rt, sid, kind, worker)

    async def approval(self, session, operation):
        job = self.active.get(session.id)
        if job is None:
            return None
        description = str(operation)
        if len(description) > 2000:
            return False
        request_id = secrets.token_urlsafe(16)
        future = asyncio.get_running_loop().create_future()
        job.pending[request_id] = future
        job.status = "waiting_approval"
        job.emit(
            "approval_required",
            request_id=request_id,
            tool="Codex",
            arguments={"operation": safe(description, 2000)},
        )
        try:
            return await asyncio.wait_for(future, 120)
        except TimeoutError:
            return False
        finally:
            job.pending.pop(request_id, None)
            job.status = "running"


async def start():
    global _bridge
    instance = Bridge()
    if not instance.secret:
        return
    socket_path().parent.mkdir(mode=0o700, exist_ok=True)
    await instance.server.start()
    _bridge = instance


async def stop():
    global _bridge
    instance = _bridge
    _bridge = None
    if instance is not None:
        await instance.server.close()


async def approval_for(session, operation):
    if _bridge is None:
        return None
    return await _bridge.approval(session, operation)


async def record_turn(user, profile, session_id, request_id, prompt, text):
    # A failed history write must not change a completed Codex task's status.
    try:
        await asyncio.to_thread(
            history_store().record,
            str(user),
            profile,
            session_id,
            request_id,
            prompt,
            text,
        )
    except (OSError, sqlite3.Error, ValueError):
        logging.getLogger(__name__).warning("Codex display history write failed")
