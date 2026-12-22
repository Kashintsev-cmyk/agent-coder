"""One thread and one streamed turn per connection."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import Self

from agent_coder.image_attachment import ImageAttachment
from agent_coder.isolated_tests import check_allowed, run_suite
from agent_coder.standard.paths import bots_dir
from agent_coder.workspace_lock import WorkspaceLease

from .approvals import describe
from .model_settings import Catalog, ModelChoice, ModelSettings, parse_choices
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
        reasoning_effort: str | None = None,
        write: bool = False,
        approve: Callable[[str], Awaitable[bool]] | None = None,
        lease: WorkspaceLease | None = None,
        on_process_started: Callable[[int], Awaitable[None]] | None = None,
        on_thread_ready: Callable[[str], Awaitable[None]] | None = None,
        on_turn_started: Callable[[str], Awaitable[None]] | None = None,
    ):
        self._approve = approve
        self._decisions: set[asyncio.Task[None]] = set()
        self._requested: set[str] = set()
        self._changes: dict[tuple[str, str, str], list[Message]] = {}
        self._ready = asyncio.Event()
        self._lease = lease
        self._on_process = on_process_started
        self._on_thread = on_thread_ready
        self._on_turn = on_turn_started
        self.terminal_status: str | None = None
        self._io = Transport(workspace, binary, home, write)
        self._managed_tests = lease is not None and check_allowed(self._io.cwd, write)
        self._binding = binding
        settings = ModelSettings(model, reasoning_effort)
        self._model = settings.model
        self._effort = settings.effort
        self.reported_model: str | None = None
        self.reported_effort: str | None = None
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
                if not (self._io.proc):
                    raise RuntimeError("Codex process unavailable")
                await self._on_process(self._io.proc.pid)
            init: Message = {
                "clientInfo": {"name": "agent_coder_telegram", "version": "0.1.0"}
            }
            if self._managed_tests:
                init["capabilities"] = {"experimentalApi": True}
            info = await self._call("initialize", init)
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

    async def _decide(self, msg: Message) -> None:
        response = refuse(msg)
        try:
            async with asyncio.timeout(90):
                p = msg["params"]
                await self._ready.wait()
                key = (p["threadId"], p["turnId"], p["itemId"])
                if (
                    not self._closing
                    and not self._finished.is_set()
                    and self._approve
                    and key[:2] == (self.thread_id, self.turn_id)
                    and key[2]
                ):
                    changes = self._changes.pop(key, [])
                    operation = describe(msg, self._io.cwd, changes)
                    if (
                        operation
                        and await self._approve(operation)
                        and not self._closing
                        and not self._finished.is_set()
                        and describe(msg, self._io.cwd, changes) == operation
                    ):
                        response = {"id": msg["id"], "result": {"decision": "accept"}}
        except (Exception, asyncio.CancelledError):
            pass
        with suppress(Exception):
            async with asyncio.timeout(2):
                await self._io.send(response)

    async def _managed_check(self, msg: Message) -> None:
        """Only fixed checks, same admitted lease, no caller-supplied paths or shell."""
        response: Message = {
            "id": msg["id"],
            "result": {
                "success": False,
                "contentItems": [{"type": "inputText", "text": "Check not permitted"}],
            },
        }
        try:
            await self._ready.wait()
            params = msg["params"]
            args = params.get("arguments") if isinstance(params, dict) else None
            if (
                self._managed_tests
                and self._io.write
                and check_allowed(self._io.cwd, True)
                and self._lease is not None
                and not self._closing
                and not self._finished.is_set()
                and params.get("threadId") == self.thread_id
                and params.get("turnId") == self.turn_id
                and isinstance(args, dict)
            ):
                if (
                    params.get("tool") == "agent_coder_check"
                    and set(args) == {"check"}
                    and args["check"] in ("preflight", "pytest", "ruff")
                ):
                    ok, output = await run_suite(
                        self._io.cwd, self._lease, args["check"]
                    )
                elif params.get("tool") == "agent_coder_checkpoint" and set(args) == {
                    "files",
                    "message",
                }:
                    from agent_coder.git.operations import local_checkpoint

                    output = await local_checkpoint(
                        self._io.cwd, self._lease, args["files"], args["message"]
                    )
                    ok = True
                else:
                    ok, output = False, "Unknown tool or invalid arguments"
                response["result"] = {
                    "success": ok,
                    "contentItems": [{"type": "inputText", "text": output}],
                }
        except (OSError, RuntimeError, ValueError, AttributeError, KeyError, TypeError):
            response["result"]["contentItems"][0]["text"] = (
                "Operation unavailable: verify project, selected files, index, .venv and bwrap."
            )
        if not self._closing and not self._finished.is_set():
            with suppress(Exception):
                async with asyncio.timeout(2):
                    await self._io.send(response)

    async def _read(self) -> None:
        failure = CodexError("Client closed")
        try:
            while True:
                msg = await self._io.receive()
                if "method" in msg:
                    if "id" in msg:
                        key = str(msg["id"])
                        if (
                            self._managed_tests
                            and self._io.write
                            and not self._closing
                            and self.thread_id
                            and msg["method"] == "item/tool/call"
                            and key not in self._requested
                            and len(self._requested) < 100
                            and not self._decisions
                        ):
                            self._requested.add(key)
                            decision = asyncio.create_task(self._managed_check(msg))
                            self._decisions.add(decision)
                            decision.add_done_callback(self._decisions.discard)
                        elif (
                            self._approve
                            and self._io.write
                            and not self._closing
                            and self.thread_id
                            and msg["method"]
                            in {
                                "item/commandExecution/requestApproval",
                                "item/fileChange/requestApproval",
                            }
                            and key not in self._requested
                            and len(self._requested) < 100
                            and not self._decisions
                        ):
                            self._requested.add(key)
                            decision = asyncio.create_task(self._decide(msg))
                            self._decisions.add(decision)
                            decision.add_done_callback(self._decisions.discard)
                        else:
                            await self._io.send(refuse(msg))
                    else:
                        params = msg.get("params", {})
                        if (
                            msg["method"] == "item/started"
                            and self._approve
                            and self._io.write
                        ):
                            item = params.get("item") or {}
                            if (
                                item.get("type") == "fileChange"
                                and len(self._changes) < 32
                            ):
                                self._changes[
                                    (params["threadId"], params["turnId"], item["id"])
                                ] = (
                                    [
                                        {"kind": change["kind"], "path": change["path"]}
                                        for change in item["changes"][:101]
                                    ]
                                    if len(item["changes"]) <= 100
                                    else []
                                )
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

    async def list_models(self) -> Catalog:
        """Bounded, paginated server catalog; no thread or generation."""
        choices: dict[str, ModelChoice] = {}
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(8):
            params: Message = {"limit": 50, "includeHidden": False}
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._call("model/list", params)
            for choice in parse_choices(result.get("data")):
                existing = choices.get(choice.model)
                if existing is not None and existing != choice:
                    raise CodexError("Inconsistent model catalog")
                choices[choice.model] = choice
            if len(choices) > 200:
                raise CodexError("Model catalog too large")
            cursor = result.get("nextCursor")
            if cursor is None:
                return Catalog(tuple(choices.values()), True)
            if (
                not isinstance(cursor, str)
                or not cursor
                or len(cursor) > 4096
                or cursor in seen
            ):
                raise CodexError("Invalid model catalog cursor")
            seen.add(cursor)
        raise CodexError("Model catalog pagination limit")

    async def limits(self) -> Message:
        return await self._call("account/rateLimits/read", {})

    async def stream(
        self,
        text: str,
        *,
        resume: str | None = None,
        image: ImageAttachment | None = None,
    ) -> AsyncIterator[Message]:
        """Yield turn notifications including the terminal event. Caller owns deadline."""
        if self._used or not self._reader:
            raise CodexError("Open a new client for each turn")
        self._used = True
        options = policy(self._io.cwd)
        params = dict(
            options, sandbox="workspace-write" if self._io.write else "read-only"
        )
        from .protocol import developer_rules

        params["developerInstructions"] = developer_rules(
            self._managed_tests, dynamic_tools=resume is None
        )
        bots_root = json.dumps(str(bots_dir().resolve()), ensure_ascii=False)
        params["developerInstructions"] += (
            f" Other projects under {bots_root} may be inspected as read-only "
            "references. Keep edits, tests and local commits in the selected workspace. "
            "For a requested push, direct the user to the confirmed project action "
            "in Web or /push in Telegram."
        )
        if self._managed_tests and resume is None:
            params["dynamicTools"] = [
                {
                    "type": "function",
                    "name": "agent_coder_check",
                    "description": (
                        "Run an offline isolated check in the selected project "
                        "using bwrap. No arbitrary commands or network. "
                        "Select preflight, pytest or ruff."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "check": {
                                "type": "string",
                                "enum": ["preflight", "pytest", "ruff"],
                            }
                        },
                        "required": ["check"],
                        "additionalProperties": False,
                    },
                },
                {
                    "type": "function",
                    "name": "agent_coder_checkpoint",
                    "description": (
                        "Create a local commit on the selected project's current branch. "
                        "Index must be initially empty; list explicit files and message. "
                        "Never pushes or merges."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "maxItems": 50,
                            },
                            "message": {"type": "string", "maxLength": 200},
                        },
                        "required": ["files", "message"],
                        "additionalProperties": False,
                    },
                },
            ]
        if self._model:
            params["model"] = self._model
        if self._effort is not None:
            params["config"] = {"model_reasoning_effort": self._effort}
        if resume is not None:
            params["threadId"] = resume
        result = await self._call(
            "thread/resume" if resume is not None else "thread/start", params
        )
        if self._model and result.get("model") != self._model:
            raise CodexError("Unexpected model")
        self.thread_id = check_thread(
            result, self._io.cwd, self._io.write, self._io.network
        )
        if resume is not None and resume != self.thread_id:
            raise CodexError("Thread mismatch")
        from .model_settings import valid_effort, valid_model

        actual = result.get("model")
        effort = result.get("reasoningEffort")
        self.reported_model = actual if valid_model(actual) else None
        self.reported_effort = effort if valid_effort(effort) else None
        if self._on_thread:
            await self._on_thread(self.thread_id)
        inputs = [{"type": "text", "text": text}]
        if image:
            inputs.append({"type": "image", "url": image.url})
        result = await self._call(
            "turn/start",
            {
                **options,
                "threadId": self.thread_id,
                "sandboxPolicy": sandbox_policy(self._io.write, self._io.network),
                "input": inputs,
                "summary": "concise",
                **({"model": self._model} if self._model else {}),
                **({"effort": self._effort} if self._effort is not None else {}),
            },
        )
        self.turn_id = identifier(result, "turn")
        if self._on_turn:
            await self._on_turn(self.turn_id)
        self._ready.set()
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
            decisions = list(self._decisions)
            for decision in decisions:
                decision.cancel()
            await asyncio.gather(*decisions, return_exceptions=True)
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
