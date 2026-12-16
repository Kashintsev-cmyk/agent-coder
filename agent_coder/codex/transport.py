"""One Linux process group and one JSONL connection per workspace."""

import asyncio
import json
import os
import signal
from contextlib import suppress
from pathlib import Path
from typing import Any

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
                for option in (
                    'sandbox_mode="workspace-write"',
                    "sandbox_workspace_write.exclude_slash_tmp=true",
                    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                    "sandbox_workspace_write.network_access=false",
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
            self.proc = await spawn(
                str(self.binary),
                "app-server",
                "--stdio",
                *args,
                lease=lease,
                cwd=cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
                limit=8 * 1024 * 1024,
            )
            assert self.proc.stderr
            self._stderr = asyncio.create_task(self._drain(self.proc.stderr))
        except BaseException:
            self._unlock()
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
        assert self.proc and self.proc.stdout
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
        assert proc.stdin and proc.stdout
        proc.stdin.close()
        # Keep draining both pipes until all writers in the group have exited.
        drain = asyncio.create_task(self._discard(proc.stdout))
        readers = [drain] + ([self._stderr] if self._stderr else [])
        stopped = False
        try:
            for sig in (None, signal.SIGTERM, signal.SIGKILL):
                if sig:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, sig)
                try:
                    async with asyncio.timeout(2):
                        await proc.wait()
                        # The leader can exit before a child holding no pipes.
                        while True:
                            os.killpg(proc.pid, 0)
                            await asyncio.sleep(0.05)
                except ProcessLookupError:
                    stopped = True
                    break
                except TimeoutError:
                    continue
            if not stopped:
                raise CodexError("Process group did not stop")
            async with asyncio.timeout(2):
                with suppress(BrokenPipeError, ConnectionResetError):
                    await proc.stdin.wait_closed()
                await asyncio.gather(*readers)
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            if stopped:
                self.proc = None
                self._unlock()

    @staticmethod
    async def _discard(stream: asyncio.StreamReader) -> None:
        while await stream.read(65536):
            pass
