from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from openai import APITimeoutError

import agent_coder.__main__ as cli
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.llm.types import LLMError
from agent_coder.telegram.handlers import task as task_handlers


def _events(errors):
    async def approve(_call):
        return True

    return LoopEvents(
        on_assistant_text=lambda *_: None,
        on_tool_call=lambda *_: None,
        on_tool_result=lambda *_: None,
        on_usage=lambda *_: None,
        on_error=errors.append,
        request_approval=approve,
    )


@pytest.mark.asyncio
async def test_cli_tier_selection_validated_and_persisted(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    session = Session.new(workspace=str(tmp_path), model="m", mode=Mode.PLAN)
    errors = []
    monkeypatch.setattr(cli.ui, "print_error", errors.append)
    monkeypatch.setattr(cli.ui, "print_success", lambda *_: None)
    await cli._handle_slash("/tier default", session)
    assert session.service_tier == "default"
    assert Session.load(session.id).service_tier == "default"
    await cli._handle_slash("/tier invalid", session)
    assert session.service_tier == "default"
    assert errors


@pytest.mark.asyncio
@pytest.mark.parametrize("balance_error", [False, True])
async def test_loop_provider_error_preserves_task_and_gates_tier_hint(
    tmp_path, monkeypatch, balance_error
):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(config, "SERVICE_TIER", "flex")
    monkeypatch.setattr(config, "MODEL_ROUTER_ENABLED", False)
    session = Session.new(workspace=str(tmp_path), model="m", mode=Mode.PLAN)
    errors = []
    tiers = []

    class Client:
        async def chat(self, **kwargs):
            tiers.append(kwargs["service_tier"])
            if balance_error:
                raise LLMError("недостаточно средств", retryable=False, code=402)
            raise APITimeoutError(request=httpx.Request("POST", "https://example.com"))

    registry = SimpleNamespace(openai_schemas=lambda _mode: [])
    loop = AgentLoop(
        client=Client(), registry=registry, session=session, events=_events(errors)
    )
    result = await loop.run("задача")
    assert result.provider_error
    assert result.tier_hint is not balance_error
    assert ("default" in errors[-1]) is not balance_error
    assert session.task_state["id"]
    assert tiers == ["flex"]
    assert not session.service_tier


@pytest.mark.asyncio
async def test_telegram_provider_error_offers_resume_without_auto_run(monkeypatch):
    class Client:
        async def start(self):
            pass

        async def close(self):
            pass

    class Runner:
        def __init__(self, *_):
            pass

        def events(self):
            return SimpleNamespace()

        async def flush(self):
            pass

    calls = []

    class Loop:
        def __init__(self, **_kwargs):
            pass

        async def run(self, *args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(
                watchdog_triggered=False, provider_error=True, tier_hint=True
            )

    messages = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            messages.append((text, kwargs))
            return SimpleNamespace(message_id=1)

    monkeypatch.setattr(task_handlers, "LLMClient", Client)
    monkeypatch.setattr(task_handlers, "_TaskRunner", Runner)
    monkeypatch.setattr(task_handlers, "AgentLoop", Loop)
    session = SimpleNamespace(
        id="session-1",
        task_state={"id": "task-1"},
        mode=Mode.PLAN,
        yolo=False,
        save=lambda: None,
    )
    await task_handlers._run_task(Bot(), 42, session, "task")
    assert len(calls) == 1
    message = next((text, kw) for text, kw in messages if "default" in text)
    assert "/current" in message[0]
    buttons = message[1]["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == "continue_task:session-1:task-1"
