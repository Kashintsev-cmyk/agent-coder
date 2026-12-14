"""Гарантии доступности полного результата инструмента."""

from unittest.mock import Mock

import pytest

from agent_coder.agent import history_archive
from agent_coder.agent.tool_results import append_tool_result
from agent_coder.config import config
from agent_coder.llm.types import ToolCall


@pytest.mark.parametrize(
    "tool_name,size,archive_result,available,archive_calls",
    [
        ("read_file", 100, 0, True, 0),
        ("read_file", 2000, 1, True, 1),
        ("read_file", 2000, 0, False, 1),
        ("search_history", 2000, 1, False, 0),
    ],
    ids=[
        "complete",
        "truncated-archived",
        "truncated-archive-failed",
        "truncated-history-search",
    ],
)
def test_full_result_availability(
    monkeypatch,
    tool_name,
    size,
    archive_result,
    available,
    archive_calls,
):
    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 500)

    archive = Mock(return_value=archive_result)
    monkeypatch.setattr(history_archive, "append_messages", archive)

    session = Mock()
    session.id = "delivery-test"
    session.tool_result_meta = {}

    call = ToolCall(
        id="call-1",
        name=tool_name,
        arguments={},
    )

    output = "x" * size

    result = append_tool_result(
        session,
        call,
        output,
        save=False,
    )

    assert result is available
    assert archive.call_count == archive_calls
    session.add_message.assert_called_once()
    session.save.assert_not_called()

    message = session.add_message.call_args.args[0]
    assert message["tool_call_id"] == call.id

    content = message["content"]

    if size <= 500:
        assert output in content
    else:
        assert "вывод усечён" in content

    if archive_calls and archive_result == 1:
        assert "search_history message_id=" in content
        archived = archive.call_args.args[1][0]
        assert output in archived["content"]
    else:
        assert "search_history message_id=" not in content
