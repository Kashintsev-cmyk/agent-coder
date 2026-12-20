"""Shared lifecycle for an AgentLoop execution session."""

from __future__ import annotations

from contextlib import suppress

from agent_coder.agent.loop import AgentLoop, LoopEvents, LoopResult
from agent_coder.agent.session import Session
from agent_coder.llm.client import LLMClient
from agent_coder.tools import ToolRegistry, build_registry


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
    ) -> None:
        self.session = session
        self.events = events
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
