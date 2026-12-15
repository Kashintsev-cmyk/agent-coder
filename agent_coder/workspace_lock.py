"""Cooperative Linux worktree exclusion shared by all executors."""

import asyncio
import fcntl
import math
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any


class WorkspaceBusy(RuntimeError):
    """The workspace remained locked until the acquisition deadline."""


def workspace_root(workspace: Path) -> Path:
    path = workspace.resolve(strict=True)
    if not path.is_dir():
        raise NotADirectoryError(path)
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), path)


class WorkspaceLease:
    def __init__(self, root: Path, fd: int):
        self.root = root
        self._fd: int | None = fd

    def release(self) -> None:
        # Never LOCK_UN: a child supervisor can still own the same open file
        # description after cancellation or abrupt death of the application.
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def command(self, *argv: str) -> tuple[tuple[str, ...], tuple[int, ...]]:
        if self._fd is None:
            raise RuntimeError("Workspace lease expired")
        guard = Path(__file__).with_name("_workspace_guard.py")
        return (sys.executable, "-I", "-S", str(guard), *argv), (self._fd,)


_current: ContextVar[WorkspaceLease | None] = ContextVar(
    "workspace_lease", default=None
)


async def acquire(workspace: Path, *, timeout: float = 0) -> WorkspaceLease:
    """Fail fast by default. Contended waits never block the event loop."""
    if timeout < 0 or not math.isfinite(timeout):
        raise ValueError("Invalid lock timeout")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        root = workspace_root(workspace)
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise
        else:
            return WorkspaceLease(root, fd)
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise WorkspaceBusy("Workspace lock unavailable")
        await asyncio.sleep(min(0.05, remaining))


@asynccontextmanager
async def hold(workspace: Path, *, timeout: float = 0) -> AsyncIterator[WorkspaceLease]:
    lease = await acquire(workspace, timeout=timeout)
    token = _current.set(lease)
    try:
        yield lease
    finally:
        _current.reset(token)
        lease.release()


def current_lease() -> WorkspaceLease | None:
    return _current.get()


async def spawn(
    *argv: str, lease: WorkspaceLease | None = None, **kwargs: Any
) -> asyncio.subprocess.Process:
    """Use a separate group for subprocesses participating in a lease."""
    lease = lease or current_lease()
    if lease is not None:
        argv, fds = lease.command(*argv)
        kwargs.update(pass_fds=fds, start_new_session=True)
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


def kill(proc: asyncio.subprocess.Process) -> None:
    """A guarded command runs alongside its proxy in a dedicated group."""
    with suppress(ProcessLookupError):
        if current_lease() is not None:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
