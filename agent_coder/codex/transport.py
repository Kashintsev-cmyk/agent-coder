"""One Linux process group and one JSONL connection per workspace."""

import asyncio
import fcntl
import json
import os
import signal
from contextlib import suppress
from pathlib import Path
from typing import Any

type Message = dict[str, Any]


class CodexError(Exception):
    """Sanitized failure, safe to report without dumping RPC payloads."""


class Transport:
    def __init__(self, workspace: Path, binary: Path):
        self.cwd = workspace.resolve(strict=True)
        self.binary = binary.resolve(strict=True)
        self.proc: asyncio.subprocess.Process | None = None
        self._lock: int | None = None
        self._stderr: asyncio.Task[None] | None = None
        self.stderr_bytes = 0
        self._writer = asyncio.Lock()

    async def start(self) -> None:
        if self._lock is not None:
            raise CodexError("Already started")
        # Use the nearest worktree root even when called from a subdirectory.
        root = next(
            (p for p in (self.cwd, *self.cwd.parents) if (p / ".git").exists()),
            self.cwd,
        )
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise CodexError("Workspace lock unavailable") from exc
        self._lock = fd
        env = {
            k: os.environ[k]
            for k in ("HOME", "USER", "LANG", "PATH")
            if k in os.environ
        }
        try:
            self.proc = await asyncio.create_subprocess_exec(
                str(self.binary),
                "app-server",
                "--stdio",
                cwd=self.cwd,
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
            os.close(self._lock)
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
