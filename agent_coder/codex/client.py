"""One thread and one streamed turn per connection."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import Self

from agent_coder.workspace_lock import WorkspaceLease

from .protocol import check_thread, identifier, policy, refuse, sandbox_policy
from .transport import CodexError, Message, Transport


class CodexClient:
    def __init__(
        self,
        workspace: Path,
        binary: Path,
        *,
        home: Path | None = None,
        binding: Path | None = None,
        model: str | None = None,
        write: bool = False,
        lease: WorkspaceLease | None = None,
        on_process_started: Callable[[int], Awaitable[None]] | None = None,
        on_thread_ready: Callable[[str], Awaitable[None]] | None = None,
        on_turn_started: Callable[[str], Awaitable[None]] | None = None,
    ):
        self._lease = lease
        self._on_process = on_process_started
        self._on_thread = on_thread_ready
        self._on_turn = on_turn_started
        self.terminal_status: str | None = None
        self._io = Transport(workspace, binary, home, write)
        self._binding = binding
        self._model = model
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Message]] = {}
        self._events: asyncio.Queue[Message] = asyncio.Queue(256)
        self._failure: CodexError | None = None
        self._closing: asyncio.Task[None] | None = None
        self._seq = 0
        self._used = False
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self._finished = asyncio.Event()
        self.user_agent = ""

    async def __aenter__(self) -> Self:
        if self._reader or self._closing:
            raise CodexError("Single-use client")
        await self._io.start(self._lease)
        self._reader = asyncio.create_task(self._read())
        try:
            if self._on_process:
                assert self._io.proc
                await self._on_process(self._io.proc.pid)
            info = await self._call(
                "initialize",
                {"clientInfo": {"name": "agent_coder_telegram", "version": "0.1.0"}},
            )
            self.user_agent = info["userAgent"]
            await self._io.send({"method": "initialized"})
            account = await self._call("account/read", {"refreshToken": False})
            if (account.get("account") or {}).get("type") != "chatgpt":
                raise CodexError("ChatGPT login required")
            if self._binding and self._io.home:
                from .profiles import pin

                pin(self._binding, self._io.home, account)
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def _call(self, method: str, params: Message) -> Message:
        if self._failure:
            raise self._failure
        self._seq += 1
        key = self._seq
        future = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            async with asyncio.timeout(20):
                await self._io.send({"id": key, "method": method, "params": params})
                return await future
        finally:
            self._pending.pop(key, None)

    async def _read(self) -> None:
        failure = CodexError("Client closed")
        try:
            while True:
                msg = await self._io.receive()
                if "method" in msg:
                    if "id" in msg:
                        await self._io.send(refuse(msg))
                    else:
                        params = msg.get("params", {})
                        if (
                            msg["method"] == "turn/completed"
                            and params.get("threadId") == self.thread_id
                            and identifier(params, "turn") == self.turn_id
                        ):
                            self.terminal_status = params["turn"]["status"]
                            self._finished.set()
                        self._events.put_nowait(msg)
                    continue
                future = self._pending.get(msg["id"])
                if not future or future.done():
                    continue
                if "error" in msg:
                    code = msg["error"]["code"]
                    future.set_exception(CodexError(f"RPC error {code}"))
                elif isinstance(msg.get("result"), dict):
                    future.set_result(msg["result"])
                else:
                    raise CodexError("Invalid RPC result")
        except CodexError as exc:
            failure = exc
        except asyncio.QueueFull:
            failure = CodexError("Event backlog exceeded")
        except Exception:
            failure = CodexError("Invalid RPC message or connection failure")
        finally:
            self._failure = failure
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(failure)
            with suppress(asyncio.QueueFull):
                self._events.put_nowait({})

    async def limits(self) -> Message:
        return await self._call("account/rateLimits/read", {})

    async def stream(
        self, text: str, *, resume: str | None = None
    ) -> AsyncIterator[Message]:
        """Yield turn notifications including the terminal event. Caller owns deadline."""
        if self._used or not self._reader:
            raise CodexError("Open a new client for each turn")
        self._used = True
        options = policy(self._io.cwd)
        params = dict(
            options, sandbox="workspace-write" if self._io.write else "read-only"
        )
        if self._model:
            params["model"] = self._model
        if resume is not None:
            params["threadId"] = resume
        result = await self._call(
            "thread/resume" if resume is not None else "thread/start", params
        )
        if self._model and result.get("model") != self._model:
            raise CodexError("Unexpected model")
        self.thread_id = check_thread(result, self._io.cwd, self._io.write)
        if resume is not None and resume != self.thread_id:
            raise CodexError("Thread mismatch")
        if self._on_thread:
            await self._on_thread(self.thread_id)
        result = await self._call(
            "turn/start",
            {
                **options,
                "threadId": self.thread_id,
                "sandboxPolicy": sandbox_policy(self._io.write),
                "input": [{"type": "text", "text": text}],
            },
        )
        self.turn_id = identifier(result, "turn")
        if self._on_turn:
            await self._on_turn(self.turn_id)
        while True:
            if self._failure and self._events.empty():
                raise self._failure
            event = await self._events.get()
            if not event:
                raise self._failure or CodexError("Stream closed")
            data = event.get("params", {})
            if event["method"] == "account/rateLimits/updated":
                yield event
                continue
            if data.get("threadId") != self.thread_id:
                continue
            if data.get("turnId") not in (None, self.turn_id):
                continue
            if event["method"] == "turn/completed":
                if identifier(data, "turn") != self.turn_id:
                    continue
                if data["turn"]["status"] not in ("completed", "failed", "interrupted"):
                    raise CodexError("Invalid terminal status")
                self.terminal_status = data["turn"]["status"]
                self._finished.set()
                yield event
                return
            yield event

    async def interrupt(self) -> None:
        if self.turn_id and not self._finished.is_set():
            async with asyncio.timeout(10):
                await self._call(
                    "turn/interrupt",
                    {"threadId": self.thread_id, "turnId": self.turn_id},
                )
                await self._finished.wait()

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        # Every cancellation must leave the shared cleanup task intact.
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _close(self) -> None:
        try:
            if self._reader and not self._reader.done():
                with suppress(CodexError, TimeoutError, OSError):
                    await self.interrupt()
        finally:
            try:
                if self._reader:
                    self._reader.cancel()
                    await asyncio.gather(self._reader, return_exceptions=True)
            finally:
                await self._io.close()
