"""One supervised Linux process tree and one JSONL connection per workspace."""

import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from agent_coder.workspace_env import network_allowed, project_temp_env, project_uv_env
from agent_coder.workspace_lock import (
    WorkspaceBusy,
    WorkspaceLease,
    acquire,
    spawn,
)

type Message = dict[str, Any]


class CodexError(Exception):
    """Sanitized failure, safe to report without dumping RPC payloads."""


class Transport:
    def __init__(
        self,
        workspace: Path,
        binary: Path,
        home: Path | None = None,
        write: bool = False,
    ):
        self.write = write
        self.home = home
        self.cwd = workspace.resolve(strict=True)
        self.network = network_allowed(self.cwd, write)
        self.binary = binary.resolve(strict=True)
        self.proc: asyncio.subprocess.Process | None = None
        self._lock: WorkspaceLease | None = None
        self._stderr: asyncio.Task[None] | None = None
        self.stderr_bytes = 0
        self._writer = asyncio.Lock()

    async def start(self, lease: WorkspaceLease | None = None) -> None:
        if self.proc is not None or self._lock is not None:
            raise CodexError("Already started")
        # A manager can reserve the workspace before admitting a request.
        # It retains the lease until both cleanup and persistence finish.
        if lease is None:
            try:
                self._lock = await acquire(self.cwd, timeout=0.25)
            except WorkspaceBusy as exc:
                raise CodexError("Workspace lock unavailable") from exc
            lease = self._lock
        env = {
            k: os.environ[k]
            for k in ("HOME", "USER", "LANG", "PATH")
            if k in os.environ
        }
        try:
            args = []
            if self.write:
                uv_env = {**project_uv_env(self.cwd), **project_temp_env(self.cwd)}
                uv_env["UV_PYTHON_DOWNLOADS"] = "never"
                env.update(uv_env)
                for key, value in uv_env.items():
                    encoded = json.dumps(value, ensure_ascii=False)
                    args.extend(["-c", f"shell_environment_policy.set.{key}={encoded}"])
                for option in (
                    'sandbox_mode="workspace-write"',
                    "sandbox_workspace_write.exclude_slash_tmp=true",
                    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                    f"sandbox_workspace_write.network_access={str(self.network).lower()}",
                    "sandbox_workspace_write.writable_roots=[]",
                ):
                    args.extend(["-c", option])
            if self.home:
                if self.home.resolve(strict=True) != self.home:
                    raise CodexError("Profile home changed")
                env["CODEX_HOME"] = str(self.home)
                args.extend(["-c", 'cli_auth_credentials_store="file"'])
            try:
                cwd = lease.checked_cwd(self.cwd)
            except (OSError, RuntimeError) as exc:
                raise CodexError("Wrong workspace lease") from exc
            launch = asyncio.create_task(
                spawn(
                    str(self.binary),
                    "app-server",
                    "--stdio",
                    *args,
                    lease=lease,
                    managed=True,
                    cwd=cwd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    start_new_session=True,
                    limit=8 * 1024 * 1024,
                )
            )
            try:
                self.proc = await asyncio.shield(launch)
            except asyncio.CancelledError:
                # A subprocess may already exist when its creator is cancelled.
                # Retain its handle and stop it before returning.
                while not launch.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(launch)
                self.proc = launch.result()
                raise
            if not (self.proc.stderr):
                raise RuntimeError("Codex stderr unavailable")
            self._stderr = asyncio.create_task(self._drain(self.proc.stderr))
        except BaseException:
            if self.proc is None:
                self._unlock()
            else:
                cleanup = asyncio.create_task(self.close())
                while not cleanup.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(cleanup)
                cleanup.result()
            raise

    async def _drain(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(65536):
            self.stderr_bytes += len(chunk)

    async def send(self, message: Message) -> None:
        async with self._writer:
            if not self.proc or not self.proc.stdin:
                raise CodexError("Transport closed")
            self.proc.stdin.write(json.dumps(message).encode() + b"\n")
            await self.proc.stdin.drain()

    async def receive(self) -> Message:
        if not (self.proc and self.proc.stdout):
            raise RuntimeError("Codex stdout unavailable")
        try:
            line = await self.proc.stdout.readline()
            if not line:
                raise CodexError("App Server EOF")
            data = json.loads(line)
        except (ValueError, RecursionError):
            raise CodexError("Invalid or oversized JSONL frame") from None
        if not isinstance(data, dict):
            raise CodexError("Expected RPC object")
        return data

    def _unlock(self) -> None:
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    async def close(self) -> None:
        proc = self.proc
        if not proc:
            return

        if not (proc.stdin and proc.stdout and proc.stderr):
            raise RuntimeError("Codex process pipes unavailable")
        proc.stdin.close()
        drain = asyncio.create_task(self._discard(proc.stdout))
        stderr = self._stderr or asyncio.create_task(self._drain(proc.stderr))
        readers = [drain, stderr]
        stopped = False
        try:
            # Give the app server a chance to exit on EOF. If it does not,
            # request termination from the launcher, not a guessed process
            # group. The subreaper escalates and reaps adopted descendants.
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 8)
                except TimeoutError as exc:
                    raise CodexError("Managed Codex tree still stopping") from exc
            stopped = True
            async with asyncio.timeout(2):
                with suppress(BrokenPipeError, ConnectionResetError):
                    await proc.stdin.wait_closed()
                await asyncio.gather(*readers)
        finally:
            try:
                if not stopped:
                    # Cancellation or a cleanup deadline must not leave the
                    # managed launcher waiting indefinitely for an EOF.
                    with suppress(ProcessLookupError):
                        proc.terminate()
                for task in readers:
                    task.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
            finally:
                if stopped:
                    self.proc = None
                self._stderr = stderr if stopped else None
                # The supervisor inherited the same flock and keeps it until
                # its last descendant exits. Never unlock the description.
                self._unlock()

    @staticmethod
    async def _discard(stream: asyncio.StreamReader) -> None:
        while await stream.read(65536):
            pass
