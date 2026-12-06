"""Tool results are preserved losslessly in the live session history."""

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.llm.types import ToolCall


class _EmptyRegistry:
    def openai_schemas(self, mode):
        return []

    def get(self, name):
        return None


def test_append_tool_result_preserves_full_result(monkeypatch) -> None:
    session = Session(id="test-tool-result", workspace="/tmp", model="m", mode=Mode.ACT)

    async def request_approval(tc):
        return True

    events = LoopEvents(
        on_assistant_text=lambda *a: None,
        on_tool_call=lambda *a: None,
        on_tool_result=lambda *a: None,
        on_usage=lambda *a: None,
        on_error=lambda *a: None,
        request_approval=request_approval,
    )
    loop = AgentLoop(
        session=session,
        client=None,  # type: ignore[arg-type]
        registry=_EmptyRegistry(),  # type: ignore[arg-type]
        events=events,
    )

    archived = []
    monkeypatch.setattr(
        loop_mod.history_archive,
        "append_messages",
        lambda session_id, messages: archived.extend(messages) or len(messages),
    )
    monkeypatch.setattr(session, "save", lambda: None)

    result = "header\\n" + "important output line\\n" * 20_000 + "TAIL_MARKER"
    call = ToolCall(id="call-1", name="run_command", arguments={})

    loop._append_tool_result(call, result)

    expected = {"role": "tool", "tool_call_id": "call-1", "content": result}
    assert session.messages[-1] == expected
    assert archived == [expected]
