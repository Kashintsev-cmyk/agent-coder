"""F2: усечение tool-результата при записи в историю сессии."""

from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.llm.types import ToolCall


def _loop(session: Session) -> AgentLoop:
    events = LoopEvents(
        on_assistant_text=lambda *a: None,
        on_tool_call=lambda *a: None,
        on_tool_result=lambda *a: None,
        on_usage=lambda *a: None,
        on_error=lambda *a: None,
        request_approval=lambda tc: _approve(),
    )
    return AgentLoop(
        session=session,
        client=None,  # type: ignore[arg-type]
        registry=None,  # type: ignore[arg-type]
        events=events,
    )


async def _approve() -> bool:
    return True


def _session(tmp_path) -> Session:
    return Session(id="trunc", workspace=str(tmp_path), model="m", mode=Mode.ACT)


def _write_call(call_id: str) -> ToolCall:
    """write_file — доверенный вывод агента, без provenance-обёртки."""
    return ToolCall(id=call_id, name="write_file", arguments={"path": "a.py"})


def test_short_result_is_not_changed(tmp_path, monkeypatch) -> None:
    session = _session(tmp_path)
    monkeypatch.setattr(session, "save", lambda: None)
    loop = _loop(session)

    loop._append_tool_result(_write_call("c1"), "ok")

    assert session.messages[-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "ok",
    }


def test_long_result_is_truncated_with_both_markers(tmp_path, monkeypatch) -> None:
    session = _session(tmp_path)
    monkeypatch.setattr(session, "save", lambda: None)
    loop = _loop(session)
    limit = config.TOOL_RESULT_MAX_CHARS
    head_part = "HEAD_ERROR_CONTEXT\n"
    tail_part = "\nFINAL_SUMMARY_TAIL"
    result = head_part + "x" * (limit * 2) + tail_part

    loop._append_tool_result(_write_call("c2"), result)

    content = session.messages[-1]["content"]
    assert session.messages[-1]["tool_call_id"] == "c2"
    assert session.messages[-1]["role"] == "tool"
    # Маркер с полным размером и подсказкой.
    assert f"вывод усечён до {limit} симв." in content
    assert f"из {len(result)}" in content
    assert "--tb=short" in content
    # Голова и хвост сохранены.
    assert content.startswith(head_part)
    assert content.endswith(tail_part)
    # Итоговая длина ограничена лимитом плюс маркер, а не полным результатом.
    assert len(content) < len(result)
    assert len(content) <= limit + 200


def test_truncation_boundaries_are_70_30(monkeypatch, tmp_path) -> None:
    session = _session(tmp_path)
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 100)
    loop = _loop(session)
    result = "A" * 50 + "B" * 50 + "C" * 100  # длина 200 > 100
    fitted = loop._fit_tool_result(_write_call("c3"), result)
    assert fitted.startswith("A" * 50 + "B" * 20)  # голова 70 симв.
    assert fitted.endswith("C" * 30)  # хвост 30 симв.


def test_result_exactly_at_limit_is_unchanged(monkeypatch, tmp_path) -> None:
    session = _session(tmp_path)
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 10)
    loop = _loop(session)
    assert loop._fit_tool_result(_write_call("c4"), "0123456789") == "0123456789"
