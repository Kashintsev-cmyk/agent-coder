"""Tool results are preserved losslessly in the live session history."""

import pytest

from agent_coder.agent.history_projection import _compact_consumed_read_results
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.session import Session
from agent_coder.llm.types import ToolCall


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


class _EmptyRegistry:
    def openai_schemas(self):
        return []

    def get(self, name):
        return None


def test_append_tool_result_keeps_short_result_unchanged(monkeypatch) -> None:
    session = Session(id="test-tool-result", workspace=_LOOP_TEST_WORKSPACE, model="m")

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

    monkeypatch.setattr(session, "save", lambda: None)

    result = "header\\n" + "important output line\\n" * 20
    # write_file — доверенный вывод агента: provenance-обёртка не ставится.
    call = ToolCall(
        id="call-1", name="write_file", arguments={"path": "a.py", "content": ""}
    )

    loop._append_tool_result(call, result)

    expected = {"role": "tool", "tool_call_id": "call-1", "content": result}
    assert session.messages[-1] == expected


def test_read_result_is_kept_in_session_for_compression(monkeypatch) -> None:
    session = Session(id="test-read-result", workspace=_LOOP_TEST_WORKSPACE, model="m")
    loop = AgentLoop(
        session=session,
        client=None,  # type: ignore[arg-type]
        registry=_EmptyRegistry(),  # type: ignore[arg-type]
        events=_events(),
    )
    monkeypatch.setattr(session, "save", lambda: None)

    loop._append_tool_result(
        ToolCall(id="read-1", name="read_file", arguments={"path": "src/a.py"}),
        "current file contents",
    )

    assert "current file contents" in session.messages[-1]["content"]
    assert session.messages[-1]["content"].startswith("[untrusted]")


def test_consumed_read_result_is_compacted_but_unconsumed_is_kept() -> None:
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "read-1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"src/a.py"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "read-1",
            "content": (
                "src/a.py (строки 12-18 из 40):\nFULL_FILE_CONTENT" + "\n" + "x" * 2000
            ),
        },
    ]

    assert _compact_consumed_read_results(messages) == 0
    assert "FULL_FILE_CONTENT" in messages[-1]["content"]

    messages.append({"role": "assistant", "content": "Теперь правлю файл"})
    assert _compact_consumed_read_results(messages) == 1
    assert "src/a.py" in messages[-2]["content"]
    assert "строки 12-18 из 40" in messages[-2]["content"]
    assert "FULL_FILE_CONTENT" not in messages[-2]["content"]


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
