"""Cooperative Linux worktree exclusion shared by all executors."""

import asyncio
import ctypes
import fcntl
import math
import os
import signal
import struct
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


def git_layout(root: Path) -> tuple[Path, Path] | None:
    """Recognise local standalone Git data and conventional linked worktrees."""
    root = root.resolve(strict=True)
    marker = root / ".git"
    if not os.path.lexists(marker):
        return None
    if marker.is_symlink():
        raise RuntimeError("Symlinked Git metadata")
    if marker.is_dir():
        if os.path.lexists(marker / "commondir"):
            raise RuntimeError("Unexpected common directory")
        return marker, marker
    if not marker.is_file() or marker.stat().st_size > 4096:
        raise RuntimeError("Invalid Git marker")
    prefix = marker.read_text().strip()
    if not prefix.startswith("gitdir: "):
        raise RuntimeError("Invalid Git marker")
    raw = root / prefix.removeprefix("gitdir: ")
    private = raw.resolve(strict=True)
    common = private.parent.parent
    if (
        private.parent.name != "worktrees"
        or common.name != ".git"
        or not common.is_relative_to(root.parent)
        or not private.is_dir()
        or raw.absolute() != private
    ):
        raise RuntimeError("External Git metadata")
    for name, expected in (("commondir", common), ("gitdir", marker)):
        entry = private / name
        if entry.is_symlink() or not entry.is_file() or entry.stat().st_size > 4096:
            raise RuntimeError("Invalid worktree metadata")
        if (private / entry.read_text().strip()).resolve(strict=True) != expected:
            raise RuntimeError("Worktree backlink mismatch")
    return private, common


def lock_root(root: Path) -> Path:
    layout = git_layout(root)
    return layout[1].parent if layout else root


def directory_key(path: Path) -> str:
    """Include Linux birth time when available to detect inode recycling."""
    stat = path.stat()
    key = f"{stat.st_dev}:{stat.st_ino}"
    # Linux UAPI struct statx (256 bytes), STATX_BTIME at offset 80.
    statx = getattr(ctypes.CDLL(None), "statx", None)
    if statx is not None:
        buf = ctypes.create_string_buffer(256)
        if (
            statx(-100, os.fsencode(path), 0, 0x800, buf) == 0
            and struct.unpack_from("=I", buf)[0] & 0x800
        ):
            sec, ns = struct.unpack_from("=qI", buf, 80)
            key += f":{sec}:{ns}"
    return key


class WorkspaceLease:
    def __init__(self, root: Path, fd: int, workspace: Path):
        self.workspace = workspace.resolve(strict=True)
        self._cwd: int | None = os.open(
            self.workspace, os.O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW
        )
        self.root = root
        self._lock_root = lock_root(root)
        self._root_stat = root.stat()
        self._fd: int | None = fd

    def checked_cwd(self, path: Path) -> Path:
        if (
            self._fd is None
            or self._cwd is None
            or path != self.workspace
            or path.resolve(strict=True) != path
            or workspace_root(path) != self.root
            or lock_root(self.root) != self._lock_root
            or not os.path.samestat(self.root.stat(), self._root_stat)
            or not os.path.samestat(self._lock_root.stat(), os.fstat(self._fd))
            or not os.path.samestat(path.stat(), os.fstat(self._cwd))
        ):
            raise RuntimeError("Workspace lease changed")
        # subprocess chdir runs before close_fds on Linux.
        return Path(f"/proc/self/fd/{self._cwd}")

    def release(self) -> None:
        if self._cwd is not None:
            os.close(self._cwd)
            self._cwd = None
        # Never LOCK_UN: a child supervisor can still own the same open file
        # description after cancellation or abrupt death of the application.
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def command(
        self, *argv: str, managed: bool = False
    ) -> tuple[tuple[str, ...], tuple[int, ...]]:
        if self._fd is None:
            raise RuntimeError("Workspace lease expired")
        guard = Path(__file__).with_name(
            "_codex_guard.py" if managed else "_workspace_guard.py"
        )
        parent = (str(os.getpid()),) if managed else ()
        return (sys.executable, "-I", "-S", str(guard), *parent, *argv), (self._fd,)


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
        fd = os.open(lock_root(root), os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise
        else:
            try:
                return WorkspaceLease(root, fd, workspace)
            except BaseException:
                os.close(fd)
                raise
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
    *argv: str,
    lease: WorkspaceLease | None = None,
    managed: bool = False,
    **kwargs: Any,
) -> asyncio.subprocess.Process:
    """Use a separate group for subprocesses participating in a lease."""
    lease = lease or current_lease()
    if managed and lease is None:
        raise RuntimeError("Managed Codex requires a workspace lease")
    if lease is not None:
        argv, fds = (
            lease.command(*argv, managed=True) if managed else lease.command(*argv)
        )
        kwargs.update(pass_fds=fds, start_new_session=True)
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


def kill(proc: asyncio.subprocess.Process) -> None:
    """A guarded command runs alongside its proxy in a dedicated group."""
    with suppress(ProcessLookupError):
        if current_lease() is not None:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
