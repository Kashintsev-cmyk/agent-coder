"""F7: независимые бюджеты задачи — токены, время и стоимость."""

from __future__ import annotations

import pytest

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.session import Session
from agent_coder.llm.types import (
    AssistantMessage,
    ChatResponse,
    ToolCall,
    Usage,
)


class _EmptyRegistry:
    def openai_schemas(self):
        return []

    def get(self, name):
        return None


class _ToolRegistry:
    """run_checks-заглушка: считаем вызовы в session-агрегатах."""

    def openai_schemas(self):
        return []

    def get(self, name):
        if name != "run_checks":
            return None

        class _Tool:
            read_only = True
            requires_approval = False

            def needs_approval(self, args):
                return False

            async def executor(self, args, ctx):
                from agent_coder.tools.registry import ToolExecutionResult, ToolStatus

                return ToolExecutionResult(
                    "ok", ToolStatus.SUCCESS_NO_CHANGE, exit_code=0
                )

        return _Tool()


def _events() -> LoopEvents:
    async def request_approval(tc):
        return True

    return LoopEvents(
        on_assistant_text=lambda *a: None,
        on_tool_call=lambda *a: None,
        on_tool_result=lambda *a: None,
        on_usage=lambda *a: None,
        on_error=lambda *a: None,
        request_approval=request_approval,
    )


def _session() -> Session:
    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    return s


class _Client:
    """Отвечает текстом; usage можно настроить."""

    def __init__(self, input_tokens: int = 100, output_tokens: int = 20) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return ChatResponse(
                message=AssistantMessage(
                    content="проверяю",
                    tool_calls=[
                        ToolCall(id="c1", name="run_checks", arguments={}),
                    ],
                ),
                usage=Usage(
                    input_tokens=self.input_tokens,
                    output_tokens=self.output_tokens,
                    cost=0.0,
                ),
            )
        return ChatResponse(
            message=AssistantMessage(content="готово", tool_calls=[]),
            usage=Usage(
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cost=0.0,
            ),
        )


@pytest.mark.asyncio
async def test_token_budget_stops_task(monkeypatch) -> None:
    monkeypatch.setattr(loop_mod.config, "MAX_TOKENS_PER_TASK", 150)
    monkeypatch.setattr(loop_mod.config, "MAX_TASK_SECONDS", 0)
    s = _session()
    client = _Client(input_tokens=100, output_tokens=20)
    loop = AgentLoop(
        client=client, registry=_EmptyRegistry(), session=s, events=_events()
    )

    res = await loop.run("задача")

    assert res.token_limit_reached
    assert "Лимит токенов" in res.error_message
    # Бюджет проверяется после ответа: стоп на итерации, где лимит превышен.
    assert client.calls == 2


@pytest.mark.asyncio
async def test_time_budget_stops_task(monkeypatch) -> None:
    monkeypatch.setattr(loop_mod.config, "MAX_TOKENS_PER_TASK", 0)
    # Ничтожный лимит: время уже истекло к моменту проверки → стоп до запроса.
    monkeypatch.setattr(loop_mod.config, "MAX_TASK_SECONDS", 1e-9)
    s = _session()
    client = _Client()
    loop = AgentLoop(
        client=client, registry=_EmptyRegistry(), session=s, events=_events()
    )

    res = await loop.run("задача")

    assert res.time_limit_reached
    assert "Лимит времени" in res.error_message
    assert client.calls == 0


@pytest.mark.asyncio
async def test_tool_stats_and_task_metrics_are_recorded(monkeypatch, caplog) -> None:
    monkeypatch.setattr(loop_mod.config, "MAX_TOKENS_PER_TASK", 0)
    monkeypatch.setattr(loop_mod.config, "MAX_TASK_SECONDS", 0)
    s = _session()
    loop = AgentLoop(
        client=_Client(), registry=_ToolRegistry(), session=s, events=_events()
    )

    with caplog.at_level("INFO", logger="agent_coder.agent.loop"):
        await loop.run("прогони проверки")

    stat = s.tool_stats["run_checks"]
    assert stat["calls"] == 1
    assert stat["errors"] == 0
    assert stat["duration_ms_sum"] >= 0.0
    assert any(
        "task_metrics" in rec.getMessage()
        and "llm_calls=" in rec.getMessage()
        and "llm_attempts=" in rec.getMessage()
        for rec in caplog.records
    )

    metrics = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("task_metrics ")
    ]
    endings = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("task_run_end ")
    ]

    assert len(metrics) == 1
    assert len(endings) == 1

    def field(line, key):
        return line.split(f"{key}=", 1)[1].split()[0]

    for key in ("task_id", "run_id", "session_fp"):
        assert field(metrics[0], key) != "-"
        assert field(metrics[0], key) == field(endings[0], key)

    assert "metrics_partial=false" in metrics[0]
    assert "status=completed" in endings[0]
    assert "task_active=false" in endings[0]
    assert "revision=" in endings[0]
    assert "duration_ms=" in endings[0]


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
