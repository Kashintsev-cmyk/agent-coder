"""Shared lifecycle for an AgentLoop execution session."""

from __future__ import annotations

import asyncio
import inspect
import os
import secrets
from contextlib import suppress
from dataclasses import replace

from agent_coder.agent.loop import AgentLoop, LoopEvents, LoopResult, summarize_result
from agent_coder.agent.session import Session
from agent_coder.llm.client import LLMClient
from agent_coder.log_safety import public_text
from agent_coder.model_catalog import catalog
from agent_coder.tasks.journal import TaskJournal
from agent_coder.tools import ToolRegistry, build_registry
from agent_coder.ui.tool_activity import tool_detail, tool_phase


def agent_owner(chat_id: int) -> tuple[str, str, str]:
    return ("telegram", str(chat_id), str(chat_id))


class AgentTask:
    """One journal-backed execution run and its transient session lease."""

    def __init__(self, journal, owner, session_id, task_id, fd):
        self.journal = journal
        self.owner = owner
        self.session_id = session_id
        self.id = task_id
        self._fd = fd
        self.approval_id: str | None = None

    @classmethod
    async def begin(cls, chat_id, session_id, prompt, *, origin, message_count=0):
        journal = TaskJournal()
        owner = agent_owner(chat_id)
        fd = journal.agent_session_lock(owner, session_id)
        task_id = secrets.token_urlsafe(16)
        task = cls(journal, owner, session_id, task_id, fd)
        try:
            await journal.interrupt_active(owner, "agent", session_id=session_id)
            creation = asyncio.create_task(
                journal.create(
                    task_id,
                    owner,
                    "agent",
                    session_id,
                    task_id,
                    metadata={
                        "prompt": public_text(prompt, 8000),
                        "origin": origin,
                        "message_count": message_count,
                    },
                )
            )
            try:
                await asyncio.shield(creation)
            except asyncio.CancelledError:
                while not creation.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(creation)
                creation.result()
                await task.finish("cancelled")
                raise
            return task
        except BaseException:
            task.release()
            raise

    def release(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    async def emit(self, kind, **payload):
        await self.journal.append(self.id, self.owner, kind, payload)

    async def finish(self, status, result=None, *, error=""):
        if self._fd is None:
            return
        try:
            payload = {}
            output = None
            event = "finished"
            if result is not None:
                event = "complete"
                payload = {
                    "summary": summarize_result(result) if result.completed else "",
                    "completed": result.completed,
                    "cost": result.task_cost,
                    "changed_paths": list(result.changed_paths)[:100],
                    "verification_required": result.verification_required,
                    "verification_passed": result.verification_passed,
                }
                output = public_text(result.final_text)
            elif error:
                event = "error"
                payload = {"text": public_text(error, 1000)}
            finalization = asyncio.create_task(
                self.journal.set_status(
                    self.id,
                    self.owner,
                    status,
                    event_type=event,
                    payload=payload,
                    output=output,
                )
            )
            try:
                await asyncio.shield(finalization)
            except asyncio.CancelledError:
                while not finalization.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(finalization)
                finalization.result()
                raise
        finally:
            self.release()

    def events(self, events: LoopEvents, session: Session) -> LoopEvents:
        def wrap(callback, kind, payload):
            async def emit(*args):
                try:
                    data = payload(*args)
                    if kind in {"assistant", "reasoning"}:
                        text = data["text"]
                        for offset in range(0, len(text), 8000):
                            await self.emit(kind, text=text[offset : offset + 8000])
                    else:
                        await self.emit(kind, **data)
                finally:
                    if callback is not None:
                        result = callback(*args)
                        if inspect.isawaitable(result):
                            await result

            return emit

        async def approval(call):
            request_id = secrets.token_urlsafe(16)
            self.approval_id = request_id
            decision = None
            published = False
            try:
                await self.journal.set_status(
                    self.id,
                    self.owner,
                    "waiting_approval",
                    event_type="approval_required",
                    payload={
                        "request_id": request_id,
                        "tool": call.name,
                        "arguments": call.arguments,
                        "workspace": session.workspace,
                    },
                )
                published = True
                decision = await events.request_approval(call)
                return decision
            finally:
                self.approval_id = None
                if published:
                    await self.journal.set_status(
                        self.id,
                        self.owner,
                        "running",
                        event_type="approval_resolved",
                        payload={"request_id": request_id, "approved": decision},
                    )

        def usage_payload(usage):
            model = catalog.get(session.model)
            return {
                "input_tokens": usage.input_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "output_tokens": usage.output_tokens,
                "cost": usage.cost,
                "context_tokens": session.last_input_tokens or usage.input_tokens,
                "context_limit": model.context if model else 0,
            }

        return replace(
            events,
            on_assistant_text=wrap(
                events.on_assistant_text,
                "assistant",
                lambda text: {"text": public_text(text, 1024 * 1024)},
            ),
            on_reasoning=wrap(
                events.on_reasoning,
                "reasoning",
                lambda text: {"text": public_text(text, 1024 * 1024)},
            ),
            on_tool_call=wrap(
                events.on_tool_call,
                "tool_phase",
                lambda call: {"text": tool_phase(call)},
            ),
            on_tool_status=wrap(
                events.on_tool_status,
                "tool_detail",
                lambda *args: {"text": tool_detail(*args)},
            ),
            on_usage=wrap(events.on_usage, "usage", usage_payload),
            on_error=wrap(
                events.on_error,
                "error",
                lambda text: {"text": public_text(text, 12000)},
            ),
            request_approval=approval,
        )


class AgentRuntime:
    """Own the LLM client and one reusable AgentLoop instance.

    UI adapters provide events and presentation callbacks; client lifecycle,
    registry construction, and loop creation stay in the agent core.
    Reusing the runtime across ``run`` calls preserves AgentLoop state for
    continuation waves.
    """

    def __init__(
        self,
        *,
        session: Session,
        events: LoopEvents,
        registry: ToolRegistry | None = None,
        include_web_search: bool = True,
        yolo: bool = False,
        journal_task: AgentTask | None = None,
    ) -> None:
        self.session = session
        self.events = journal_task.events(events, session) if journal_task else events
        self.registry = (
            registry
            if registry is not None
            else build_registry(include_web_search=include_web_search)
        )
        self.yolo = yolo
        self._client: LLMClient | None = None
        self._loop: AgentLoop | None = None

    async def start(self) -> None:
        if self._loop is not None:
            raise RuntimeError("AgentRuntime already started")
        client = LLMClient()
        try:
            await client.start()
            loop = AgentLoop(
                client=client,
                registry=self.registry,
                session=self.session,
                events=self.events,
                yolo=self.yolo,
            )
        except BaseException:
            with suppress(Exception):
                await client.close()
            raise
        self._client = client
        self._loop = loop

    async def run(
        self, task: str, images: list | None = None, *, continuation: bool = False
    ) -> LoopResult:
        if self._loop is None:
            raise RuntimeError("AgentRuntime is not started")
        return await self._loop.run(task, images=images, continuation=continuation)

    async def close(self) -> None:
        client, self._client = self._client, None
        self._loop = None
        if client is not None:
            await client.close()
