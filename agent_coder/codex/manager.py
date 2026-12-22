"""Bounded execution. No queue, automatic retries or replay."""

import asyncio
import fcntl
import math
import os
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from time import monotonic
from typing import Literal, Self
from uuid import uuid4

from agent_coder.git.changes import inspect_git
from agent_coder.image_attachment import ImageAttachment
from agent_coder.workspace_lock import (
    WorkspaceLease,
    acquire,
    directory_key,
    workspace_root,
)

from .client import CodexClient
from .errors import Conflict
from .limits import QuotaAction, QuotaCache, QuotaDecision, decide, quota_message
from .model_settings import Catalog, ModelSettings, fallback_catalog, valid_model
from .models import (
    ACTIVE_STATUSES,
    CodexSession,
    CodexTask,
    ErrorCode,
    OwnerRef,
    SessionStatus,
    TaskStatus,
    check_id,
)
from .store import SessionStore
from .transport import CodexError, Message


class QuotaAdmissionError(Conflict):
    def __init__(self, decision: QuotaDecision):
        self.decision = decision
        super().__init__(quota_message(decision))


class TaskHandle:
    """One event consumer. Waiting or disconnecting does not cancel the run."""

    def __init__(self, task: CodexTask):
        self.id = task.id
        self.session_id = task.session_id
        self._events: asyncio.Queue[Message | None] = asyncio.Queue(257)
        self._result: asyncio.Future[CodexTask] = (
            asyncio.get_running_loop().create_future()
        )
        self._operation: asyncio.Task[None] | None = None
        self._cancel = False
        self._consumed = False

    def _stop(self) -> None:
        if not self._cancel:
            self._cancel = True
            if self._operation:
                self._operation.cancel()

    async def wait(self) -> CodexTask:
        return await asyncio.shield(self._result)

    async def events(self) -> AsyncIterator[Message]:
        if self._consumed:
            raise Conflict("Stream already consumed")
        self._consumed = True
        while (event := await self._events.get()) is not None:
            yield event
        await self.wait()


class CodexSessionManager:
    """One manager per state directory. Only explicitly allowed worktrees."""

    def __init__(
        self,
        state_dir: Path,
        binary: Path,
        allowed_workspaces: list[Path],
        *,
        profiles: dict[str, Path] | None = None,
        profile: str = "default",
        approve: Callable[[CodexSession, str, str], Awaitable[bool]] | None = None,
        writable: set[Path] | None = None,
        workspace_provider: Callable[[], list[Path]] | None = None,
        protected_paths: set[Path] | None = None,
        protected_repositories: set[Path] | None = None,
        default_write: bool = False,
        max_concurrent_tasks: int = 2,
        task_timeout: float = 3600,
    ):
        if (
            not 1 <= max_concurrent_tasks <= 32
            or not math.isfinite(task_timeout)
            or task_timeout <= 0
        ):
            raise ValueError("Invalid execution limits")
        self.profiles = profiles or {}
        self.profile = "default"
        # Legacy profile preference, used only until owner saves new defaults.
        self.model: str | None = None
        self._model_catalog: dict[str, tuple[float, Catalog]] = {}
        self._quota_cache = QuotaCache()
        self._limit = max_concurrent_tasks
        self._timeout = task_timeout
        self._binary = binary.resolve(strict=True)
        self._allowed = {
            p.resolve(strict=True)
            for p in ([] if workspace_provider is not None else allowed_workspaces)
        }
        self._approve = approve
        self._workspace_provider = workspace_provider
        self._write_roots = frozenset(p.resolve() for p in (writable or set()))
        self._protected_paths = frozenset(
            p.resolve() for p in (protected_paths or set())
        )
        self._protected_repositories = frozenset(
            p.resolve() for p in (protected_repositories or set())
        )
        self._default_write = default_write
        self._before: dict[str, str] = {}
        self._write_sessions: dict[str, CodexSession] = {}
        self._store = SessionStore(state_dir.resolve() / "state.sqlite3")
        self._instance = uuid4().hex
        self._fd: int | None = None
        self._gate = asyncio.Lock()
        self._active: dict[str, TaskHandle] = {}
        self._unresolved: set[str] = set()
        self._workers: set[asyncio.Task[None]] = set()
        self._closing: asyncio.Task[None] | None = None
        self._ready = False
        self.select_profile(profile)

    async def __aenter__(self) -> Self:
        if self._fd is not None or self._closing:
            raise Conflict("Manager already used")
        directory = self._store.path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            directory / "manager.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise Conflict("Manager lock unavailable") from exc
        self._fd = fd
        try:
            await self._store.__aenter__()
            try:
                for name in list(self.profiles) or ["default"]:
                    await self._store.recover_default(name)
            except BaseException:
                await self._store.__aexit__()
                raise
            self._ready = True
        except BaseException:
            os.close(fd)
            self._fd = None
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.shutdown()

    def _check(self) -> None:
        if not self._ready or self._closing:
            raise Conflict("Manager unavailable")

    def _identity(self, workspace: Path) -> str:
        # Directory authorization is narrower than the shared Git lock.
        # Allowing one subdirectory must never authorize its siblings.
        if workspace not in self.workspaces:
            raise Conflict("Workspace not allowed")
        stat = workspace_root(workspace).stat()
        return f"{stat.st_dev}:{stat.st_ino}"

    @property
    def workspaces(self) -> list[Path]:
        if self._workspace_provider is None:
            return sorted(self._allowed)
        return sorted(set(self._workspace_provider()))

    def can_write(self, workspace: Path) -> bool:
        try:
            path = workspace.resolve(strict=True)
        except (OSError, RuntimeError):
            return False
        return path in self.workspaces and self._write_allowed(path)

    @staticmethod
    def _git_common_dir(path: Path) -> Path | None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["LC_ALL"] = "C"
        env["GIT_OPTIONAL_LOCKS"] = "0"
        result = subprocess.run(
            [
                "git",
                "-C",
                str(path),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            env=env,
            check=False,
        )
        if result.returncode:
            marker = workspace_root(path) / ".git"
            if (
                "not a git repository" in result.stderr
                and not marker.exists()
                and not marker.is_symlink()
            ):
                return None
            raise RuntimeError("Cannot identify Git repository")
        common = Path(result.stdout.rstrip("\n"))
        if not common.is_absolute() or not common.is_dir():
            raise RuntimeError("Invalid Git common directory")
        return common.resolve(strict=True)

    def _write_allowed(self, path: Path) -> bool:
        if not any(path.is_relative_to(root) for root in self._write_roots):
            return False
        if any(
            path.is_relative_to(protected) or protected.is_relative_to(path)
            for protected in self._protected_paths | self._protected_repositories
        ):
            return False
        if self._protected_repositories:
            try:
                shared = self._git_common_dir(path)
                for protected in self._protected_repositories:
                    other = self._git_common_dir(protected)
                    if (
                        shared is not None
                        and other is not None
                        and os.path.samestat(shared.stat(), other.stat())
                    ):
                        return False
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                # If the protected repository cannot be identified, fail closed.
                return False
        return True

    @property
    def writable(self) -> frozenset[Path]:
        return frozenset(p for p in self.workspaces if self._write_allowed(p))

    async def create_session(self, owner: OwnerRef, workspace: Path) -> CodexSession:
        self._check()
        path = workspace.resolve(strict=True)
        session = await self._store.create_session(
            owner,
            path,
            workspace_key=self._identity(path),
            directory_key=directory_key(path),
            profile_id=self.profile,
            write_enabled=self._default_write and self.can_write(path),
        )
        self._remember_write(session)
        return session

    async def get_session(self, owner: OwnerRef, session_id: str) -> CodexSession:
        self._check()
        session = await self._store.get_session(owner, session_id)
        if session.profile_id != self.profile:
            raise Conflict("Unsupported profile")
        if session.directory_key is None and self.session_available(
            session, set(self.workspaces)
        ):
            session = await self._store.bind_directory(
                session, directory_key(session.workspace)
            )
        self._remember_write(session)
        return session

    async def list_sessions(self, owner: OwnerRef) -> list[CodexSession]:
        self._check()
        sessions = [
            s
            for s in await self._store.list_sessions(owner)
            if s.profile_id == self.profile
        ]
        for session in sessions:
            self._remember_write(session)
        return sessions

    async def get_task(self, owner: OwnerRef, task_id: str) -> CodexTask:
        self._check()
        task = await self._store.get_task(owner, task_id)
        await self.get_session(owner, task.session_id)
        return task

    async def changes(self, owner: OwnerRef, sid: str, *, diff: bool = False) -> str:
        session = await self.get_session(owner, sid)
        self._verify(session)
        lease = await acquire(session.workspace)
        try:
            self._verify(session)
            now = await inspect_git(session.workspace, lease, diff=diff)
            if diff:
                return (
                    "Git diff HEAD · все отслеживаемые изменения, кроме фильтра секретов\n"
                    + now
                )
            before = self._before.get(session.last_task_id or "", "снимок недоступен")
            return f"До последней задачи\n{before}\nСейчас · git status --short (авторство не установлено)\n{now}"
        finally:
            lease.release()

    def _remember_write(self, session: CodexSession) -> None:
        if session.write_enabled and session.profile_id == self.profile:
            self._write_sessions[session.id] = session
        else:
            self._write_sessions.pop(session.id, None)

    def writing(self, sid: str) -> bool:
        """Effective mode for a previously loaded session (UI only)."""
        session = self._write_sessions.get(sid)
        return bool(
            session
            and session.profile_id == self.profile
            and self.session_available(session, set(self.workspaces))
            and self.can_write(session.workspace)
        )

    async def set_write(self, owner: OwnerRef, sid: str, enabled: bool) -> None:
        async with self._gate:
            session = await self.get_session(owner, sid)
            self._verify(session, write=enabled)
            if any(h.session_id == sid for h in self._active.values()):
                raise Conflict("Task active")
            if enabled and session.status != SessionStatus.READY:
                raise Conflict("Write unavailable")
            session = await self._store.set_write(
                owner, sid, enabled, revision=session.revision
            )
            self._remember_write(session)

    def select_profile(self, name: str) -> None:
        if (
            self._gate.locked()
            or self._active
            or name not in (list(self.profiles) or ["default"])
        ):
            raise Conflict("Profile unavailable")
        self._write_sessions.clear()
        self.profile = name
        self._quota_cache.invalidate(name)
        self.model = None

    def _client(self, path: Path) -> CodexClient:
        home = self.profiles.get(self.profile)
        binding = self._store.path.parent / f"{self.profile}.pin" if home else None
        return CodexClient(path, self._binary, home=home, binding=binding)

    async def model_defaults(self, owner: OwnerRef) -> ModelSettings:
        self._check()
        saved = await self._store.model_defaults(owner, self.profile)
        if saved is not None:
            return saved
        return ModelSettings(self.model if valid_model(self.model) else None)

    async def effective_model_settings(
        self,
        owner: OwnerRef,
        session: CodexSession | None = None,
    ) -> ModelSettings:
        self._check()
        if session is not None:
            if session.owner != owner or session.profile_id != self.profile:
                raise Conflict("Session unavailable")
            if session.model_settings is not None:
                return session.model_settings
        return await self.model_defaults(owner)

    async def _models_locked(self, *, refresh: bool = False) -> Catalog:
        cached = self._model_catalog.get(self.profile)
        if not refresh and cached is not None and monotonic() - cached[0] < 120:
            return cached[1]
        if self._active:
            raise Conflict("Busy")
        probe = self._store.path.parent / "account-check"
        probe.mkdir(mode=0o700, exist_ok=True)
        if probe.resolve(strict=True) != probe:
            raise Conflict("Unexpected profile inspection workspace")
        try:
            async with asyncio.timeout(20), self._client(probe) as client:
                result = await client.list_models()
        except (CodexError, OSError, RuntimeError, ValueError, TimeoutError):
            return fallback_catalog(os.getenv("TELEGRAM_CODEX_MODELS", ""))
        self._model_catalog[self.profile] = (monotonic(), result)
        return result

    async def read_models(self, *, refresh: bool = False) -> Catalog:
        self._check()
        async with self._gate:
            self._check()
            return await self._models_locked(refresh=refresh)

    async def set_model_settings(
        self,
        owner: OwnerRef,
        settings: ModelSettings | None,
        *,
        profile: str,
        session_id: str | None = None,
        expected_revision: int | None = None,
        expected_settings: ModelSettings | None = None,
    ) -> None:
        async with self._gate:
            self._check()
            if self.profile != profile or self._active:
                raise Conflict("Profile changed or task active")
            if session_id is not None:
                session = await self.get_session(owner, session_id)
                self._verify(session)
                if session.status != SessionStatus.READY:
                    raise Conflict("Session unavailable")
            else:
                if settings is None:
                    raise ValueError("Profile needs explicit defaults")
                session = None
            if expected_revision is not None and (
                session is None or session.revision != expected_revision
            ):
                raise Conflict("Stale model settings: reopen settings")

            if expected_settings is not None:
                current = await self.effective_model_settings(owner, session)
                if current != expected_settings:
                    raise Conflict("Stale model settings: reopen settings")

            if settings is not None and settings.model is not None:
                (await self._models_locked()).validate(settings)
            if session is not None:
                await self._store.set_model_settings(
                    owner,
                    session.id,
                    settings,
                    revision=session.revision,
                )
            elif settings is not None:
                await self._store.set_model_defaults(owner, profile, settings)

    async def set_next_effort(
        self,
        owner: OwnerRef,
        sid: str,
        effort: str | None,
        *,
        profile: str,
        expected_revision: int | None = None,
        expected_settings: ModelSettings | None = None,
    ) -> None:
        async with self._gate:
            self._check()
            if self.profile != profile or self._active:
                raise Conflict("Profile changed or task active")
            session = await self.get_session(owner, sid)
            self._verify(session)
            if expected_revision is not None and session.revision != expected_revision:
                raise Conflict("Stale model settings: reopen settings")

            current = await self.effective_model_settings(owner, session)
            if expected_settings is not None and current != expected_settings:
                raise Conflict("Stale model settings: reopen settings")

            if effort is not None and current.effort is None:
                raise ValueError(
                    "Set a persistent reasoning effort before a one-time override"
                )
            chosen = (
                ModelSettings(current.model, effort) if effort is not None else None
            )
            if chosen is not None:
                (await self._models_locked()).validate(chosen)
            await self._store.set_next_model_settings(
                owner,
                sid,
                chosen,
                revision=session.revision,
            )

    async def read_limits(self, *, auth_only: bool = False) -> Message:
        self._check()
        if self._active:
            raise Conflict("Busy")
        async with asyncio.timeout(15), self._gate:
            self._check()
            if self._active:
                raise Conflict("Unavailable")
            return await self._read_limits_locked(auth_only=auth_only)

    async def _read_limits_locked(self, *, auth_only: bool = False) -> Message:
        probe = self._store.path.parent / "account-check"
        probe.mkdir(mode=0o700, exist_ok=True)
        if probe.resolve(strict=True) != probe:
            raise Conflict("Unexpected profile inspection workspace")
        async with self._client(probe) as client:
            if auth_only:
                return {}
            data = await client.limits()
            self._quota_cache.observe(self.profile, data)
            return data

    async def _quota_decision_locked(self) -> QuotaDecision:
        snapshot = self._quota_cache.get(self.profile)

        if snapshot is None and not self._active:
            try:
                async with asyncio.timeout(15):
                    await self._read_limits_locked()
            except (OSError, TimeoutError, CodexError):
                pass

            snapshot = self._quota_cache.get(self.profile)

        return decide(snapshot)

    async def submit(
        self,
        owner: OwnerRef,
        session_id: str,
        prompt: str,
        *,
        request_id: str,
        admission_cancel: asyncio.Event | None = None,
        image: ImageAttachment | None = None,
        on_quota=None,
    ) -> TaskHandle:
        check_id(request_id)
        if not prompt.strip() or len(prompt.encode()) > 1024 * 1024:
            raise ValueError("Invalid prompt size")

        confirmed = None

        def check_cancel():
            if admission_cancel is not None and admission_cancel.is_set():
                raise asyncio.CancelledError

        check_cancel()

        while True:
            async with self._gate:
                session = await self.get_session(owner, session_id)
                previous = await self._store.find_request(owner, session_id, request_id)
                if previous:
                    if previous.id in self._active:
                        return self._active[previous.id]
                    if previous.status in ACTIVE_STATUSES:
                        raise Conflict("Unresolved earlier request")
                    replay = TaskHandle(previous)
                    replay._result.set_result(previous)
                    replay._events.put_nowait(None)
                    return replay

                if (
                    session.status != SessionStatus.READY
                    or len(self._active) >= self._limit
                ):
                    raise Conflict("Session unavailable or concurrency limit reached")

                self._verify(session)
                settings = await self.effective_model_settings(owner, session)

                if session.next_model_settings is not None:
                    if (
                        session.next_model_settings.model != settings.model
                        or settings.effort is None
                    ):
                        raise Conflict(
                            "Next-task model changed; reset the one-time effort"
                        )
                    settings = session.next_model_settings

                fingerprint = (
                    session.profile_id,
                    session.revision,
                    settings,
                )

                if confirmed is not None and confirmed != fingerprint:
                    raise Conflict("Session or model changed during confirmation")

                quota = await self._quota_decision_locked()
                check_cancel()

                if quota.action == QuotaAction.BLOCK:
                    raise QuotaAdmissionError(quota)

                if quota.action != QuotaAction.CONFIRM or confirmed == fingerprint:
                    if quota.action == QuotaAction.WARN and on_quota:
                        on_quota(quota)
                    check_cancel()
                    return await _join(
                        asyncio.create_task(
                            self._admit(session, request_id, prompt, settings, image)
                        )
                    )

                if not self._approve:
                    raise QuotaAdmissionError(quota)

            operation = (
                f"Quota Guard: остаток квоты {quota.remaining}%. "
                "Разрешить запуск одного запроса Codex?"
            )

            approval_task = asyncio.ensure_future(
                self._approve(session, request_id, operation)
            )
            cancel_task = (
                asyncio.create_task(admission_cancel.wait())
                if admission_cancel is not None
                else None
            )
            waiting: set[asyncio.Future[bool] | asyncio.Future[Literal[True]]] = {
                approval_task
            }
            if cancel_task is not None:
                waiting.add(cancel_task)

            try:
                async with asyncio.timeout(90):
                    await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    check_cancel()
                    approved = approval_task.result()
            except TimeoutError:
                approved = False
            finally:
                for task in waiting:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waiting, return_exceptions=True)

            if not approved:
                raise QuotaAdmissionError(quota)

            check_cancel()
            confirmed = fingerprint

    @staticmethod
    def session_available(session: CodexSession, catalog: set[Path]) -> bool:
        path = session.workspace
        try:
            if path not in catalog or path.resolve(strict=True) != path:
                return False
            root = workspace_root(path).stat()
            return session.workspace_key == f"{root.st_dev}:{root.st_ino}" and (
                session.directory_key is None
                or directory_key(path) == session.directory_key
            )
        except (OSError, RuntimeError):
            return False

    def _verify(self, session: CodexSession, *, write: bool = False) -> None:
        if session.directory_key is None or not self.session_available(
            session, set(self.workspaces)
        ):
            raise Conflict("Workspace changed")
        if write and not self._write_allowed(session.workspace):
            raise Conflict("Write unavailable")

    async def acknowledge_review(
        self, owner: OwnerRef, session_id: str, *, revision: int
    ) -> CodexSession:
        """Explicit acknowledgement only. Never resumes a turn."""
        async with self._gate:
            session = await self.get_session(owner, session_id)
            self._verify(session)
            lease = await acquire(session.workspace)
            try:
                return await self._store.transition_session(
                    owner, session_id, SessionStatus.READY, revision=revision
                )
            finally:
                lease.release()

    async def _admit(
        self,
        session: CodexSession,
        request_id: str,
        prompt: str,
        settings: ModelSettings,
        image: ImageAttachment | None = None,
    ) -> TaskHandle:
        lease = await acquire(session.workspace)
        try:
            self._verify(session)
            if (
                session.workspace_key in self._unresolved
                or await self._store.needs_review(session.workspace_key)
            ):
                raise Conflict("Workspace needs review")
            task = await self._store.create_task(
                session.owner, session.id, request_id=request_id, settings=settings
            )
            if task.status != TaskStatus.QUEUED:
                raise Conflict("Request already processed")
            handle = TaskHandle(task)
            self._active[task.id] = handle
            worker = asyncio.create_task(
                self._run(session, task, prompt, lease, handle, image)
            )
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)
            return handle
        except BaseException:
            lease.release()
            raise

    async def cancel(self, owner: OwnerRef, task_id: str) -> CodexTask:
        await self.get_task(owner, task_id)
        handle = self._active.get(task_id)
        if handle is None:
            return await self.get_task(owner, task_id)
        handle._stop()
        return await handle.wait()

    async def _run(
        self,
        session: CodexSession,
        task: CodexTask,
        prompt: str,
        lease: WorkspaceLease,
        handle: TaskHandle,
        image: ImageAttachment | None = None,
    ) -> None:
        owner = session.owner

        async def thread_ready(thread_id: str) -> None:
            nonlocal task
            task = await self._store.bind_thread(
                owner, task.id, thread_id, revision=task.revision
            )
            if client is not None:
                reported_model = getattr(client, "reported_model", None)
                reported_effort = getattr(client, "reported_effort", None)
                if reported_model is not None or reported_effort is not None:
                    task = await self._store.record_reported_model(
                        owner,
                        task.id,
                        revision=task.revision,
                        model=reported_model,
                        effort=reported_effort,
                    )

        async def turn_started(turn_id: str) -> None:
            nonlocal task
            task = await self._store.transition_task(
                owner,
                task.id,
                TaskStatus.RUNNING,
                revision=task.revision,
                turn_id=turn_id,
            )

        client: CodexClient | None = None

        async def execute() -> None:
            nonlocal client
            current = await self.get_session(session.owner, session.id)
            write = current.write_enabled and self.can_write(current.workspace)
            self._verify(current, write=write)
            if write:
                if len(self._before) >= 10:
                    self._before.pop(next(iter(self._before)))
                self._before[task.id] = await inspect_git(session.workspace, lease)
                self._verify(session, write=True)
            lease.checked_cwd(session.workspace)
            home = self.profiles.get(session.profile_id)

            async def approve(operation: str) -> bool:
                if not self._approve or handle._cancel:
                    return False
                return (
                    await self._approve(session, task.id, operation)
                    and not handle._cancel
                )

            client = CodexClient(
                session.workspace,
                self._binary,
                model=task.model_settings.model,
                reasoning_effort=task.model_settings.effort,
                approve=approve if self._approve else None,
                home=home,
                binding=self._store.path.parent / f"{session.profile_id}.pin"
                if home
                else None,
                write=write,
                lease=lease,
                on_thread_ready=thread_ready,
                on_turn_started=turn_started,
            )
            async with client:
                async for event in client.stream(
                    prompt,
                    resume=session.thread_id,
                    **({"image": image} if image else {}),
                ):
                    if event.get("method") == "account/rateLimits/updated":
                        data = event.get("params")
                        if isinstance(data, dict):
                            self._quota_cache.observe(
                                session.profile_id, data, partial=True
                            )
                    if handle._events.qsize() >= 256:
                        raise CodexError("Consumer backlog exceeded")
                    handle._events.put_nowait(event)

        try:
            if handle._cancel:
                result = await self._store.transition_task(
                    owner, task.id, TaskStatus.CANCELLED, revision=task.revision
                )
            else:
                task = await self._store.transition_task(
                    owner,
                    task.id,
                    TaskStatus.STARTING,
                    revision=task.revision,
                    manager_instance_id=self._instance,
                )

                error = None
                if not handle._cancel:
                    handle._operation = asyncio.create_task(execute())
                    try:
                        async with asyncio.timeout(self._timeout):
                            await handle._operation
                    except TimeoutError:
                        error = ErrorCode.TIMEOUT
                    except asyncio.CancelledError:
                        if not handle._cancel:
                            raise
                    except OSError:
                        error = ErrorCode.PROCESS
                    except Exception:
                        error = ErrorCode.PROTOCOL
                # Cancellation may have raced a SQLite commit. Re-read before CAS.
                task = await self._store.get_task(owner, task.id)
                status = client.terminal_status if client else None
                if task.status == TaskStatus.RUNNING and handle._cancel:
                    task = await self._store.transition_task(
                        owner, task.id, TaskStatus.CANCELLING, revision=task.revision
                    )
                if (
                    status in ("completed", "failed", "interrupted")
                    and task.turn_id
                    and error in (None, ErrorCode.TIMEOUT)
                ):
                    task = await self._store.transition_task(
                        owner, task.id, TaskStatus.FINALIZING, revision=task.revision
                    )
                    target = TaskStatus(status)
                    if target == TaskStatus.COMPLETED:
                        error = None
                elif (
                    handle._cancel
                    and error is None
                    and (not client or not client.thread_id)
                ):
                    target = TaskStatus.INTERRUPTED
                else:
                    target = TaskStatus.UNKNOWN
                result = await self._store.transition_task(
                    owner, task.id, target, revision=task.revision, error_code=error
                )
            handle._result.set_result(result)
        except Exception as exc:
            # A failed metadata commit must not open another session on the
            # same workspace until startup recovery can inspect the database.
            self._unresolved.add(session.workspace_key)
            handle._result.set_exception(exc)
            handle._result.exception()
        finally:
            lease.release()
            self._active.pop(handle.id, None)
            handle._events.put_nowait(None)

    async def shutdown(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        await _join(self._closing)

    async def _shutdown(self) -> None:
        async with self._gate:
            if not self._ready:
                return
            self._ready = False
            for handle in self._active.values():
                handle._stop()
            await asyncio.gather(*self._workers)
            try:
                await self._store.__aexit__()
            finally:
                if not (self._fd is not None):
                    raise RuntimeError("Manager lock unavailable")
                os.close(self._fd)
                self._fd = None


async def _join[R](task: asyncio.Task[R]) -> R:
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result
