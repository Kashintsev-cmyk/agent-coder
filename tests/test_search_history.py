"""Тесты инструмента search_history (поиск по архиву сжатой истории)."""

from __future__ import annotations

import pytest

from agent_coder.agent import history_archive
from agent_coder.agent.prompts import Mode
from agent_coder.tools.registry import ToolContext, ToolStatus
from agent_coder.tools.search_history import search_history_tool


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(history_archive.config, "SESSIONS_DIR", tmp_path)
    return ToolContext(workspace=str(tmp_path), mode=Mode.ACT, session_id="s1")


def _seed(session_id: str, msgs: list[dict]) -> None:
    history_archive.append_messages(session_id, msgs)


@pytest.mark.asyncio
async def test_empty_archive_message(ctx):
    out = await search_history_tool.executor({"query": "foo"}, ctx)
    assert "не сжималась" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_finds_in_archive(ctx):
    _seed(
        "s1",
        [
            {"role": "user", "content": "исправь функцию calculate_total в billing.py"},
            {"role": "assistant", "content": "готово, поправил calculate_total"},
        ],
    )
    out = await search_history_tool.executor({"query": "calculate_total"}, ctx)
    assert "billing.py" in out.output
    assert "[user]" in out.output
    assert "[assistant]" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_match_in_middle_of_long_tool_result(ctx):
    _seed(
        "s1", [{"role": "tool", "content": "a" * 1200 + " UNIQUE_MARKER " + "b" * 1200}]
    )
    out = await search_history_tool.executor({"query": "UNIQUE_MARKER"}, ctx)
    assert "UNIQUE_MARKER" in out.output
    header, snippet, continuation = out.output.splitlines()
    assert "id=" in header
    assert "[archive]" in header
    assert len(snippet) <= 540
    assert continuation.startswith("… next_offset=")
    assert len(out.output) < 700


@pytest.mark.asyncio
async def test_offset_reads_other_parts_of_archived_result(ctx):
    _seed("s1", [{"role": "tool", "content": "anchor " + "a" * 900 + " end_marker"}])
    out = await search_history_tool.executor({"query": "anchor", "offset": 850}, ctx)
    assert "end_marker" in out.output
    assert "offset 850/" in out.output
    invalid = await search_history_tool.executor({"query": "anchor", "offset": -1}, ctx)
    assert invalid.status == ToolStatus.ERROR


@pytest.mark.asyncio
async def test_no_match(ctx):
    _seed("s1", [{"role": "user", "content": "что-то другое"}])
    out = await search_history_tool.executor({"query": "несуществующее"}, ctx)
    assert "не найдено" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_empty_query(ctx):
    out = await search_history_tool.executor({"query": "  "}, ctx)
    assert "Ошибка" in out.output
    assert out.status == ToolStatus.ERROR


@pytest.mark.asyncio
async def test_tool_call_rendered(ctx):
    _seed(
        "s1",
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "read_file"}}],
            }
        ],
    )
    out = await search_history_tool.executor({"query": "read_file"}, ctx)
    assert "вызвал: read_file" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_multimodal_content(ctx):
    _seed(
        "s1",
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "секретный_маркер"},
                    {"type": "image_url", "image_url": {"url": "data:..."}},
                ],
            }
        ],
    )
    out = await search_history_tool.executor({"query": "секретный_маркер"}, ctx)
    assert "секретный_маркер" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


def test_registered_and_read_only():
    from agent_coder.tools import build_registry

    reg = build_registry()
    tool = reg.get("search_history")
    assert tool is not None
    assert tool.read_only
    assert tool in reg.all()


@pytest.mark.asyncio
async def test_search_active_history_without_archive(ctx):
    ctx.history_messages = ({"role": "tool", "content": "active_unique_marker"},)
    out = await search_history_tool.executor({"query": "active_unique_marker"}, ctx)
    assert "[active]" in out.output
    assert "active_unique_marker" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_search_both_sources(ctx):
    ctx.history_messages = ({"role": "tool", "content": "marker active_result"},)
    _seed(
        "s1",
        [
            {"role": "tool", "content": "marker archive_result"},
        ],
    )

    out = await search_history_tool.executor({"query": "marker"}, ctx)

    assert "[active]" in out.output
    assert "[archive]" in out.output
    assert "active_result" in out.output
    assert "archive_result" in out.output
    assert out.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_restore_by_id_after_archiving(ctx):
    content = "начало_" + "абв" * 1000 + "_конец"
    message = {
        "role": "tool",
        "tool_call_id": "call-123",
        "content": content,
    }
    ctx.history_messages = (message,)

    found = await search_history_tool.executor({"query": "начало_"}, ctx)
    identifier = found.output.split("id=", 1)[1].split()[0]

    # Переносим то же сообщение в архив.
    _seed("s1", [message])
    ctx.history_messages = ()

    restored = await search_history_tool.executor({"message_id": identifier}, ctx)

    assert "[archive]" in restored.output
    assert restored.output.split("\n", 1)[1] == content
    assert restored.status == ToolStatus.SUCCESS_NO_CHANGE


@pytest.mark.asyncio
async def test_restore_exact_pages(ctx):
    content = "0123456789" * 100
    ctx.history_messages = ({"role": "tool", "content": content},)

    found = await search_history_tool.executor({"query": "0123456789"}, ctx)
    identifier = found.output.split("id=", 1)[1].split()[0]

    restored = []
    offset = 0

    while offset < len(content):
        out = await search_history_tool.executor(
            {
                "message_id": identifier,
                "offset": offset,
                "limit": 137,
            },
            ctx,
        )

        assert out.status == ToolStatus.SUCCESS_NO_CHANGE
        lines = out.output.splitlines()
        chunk = lines[1]

        assert chunk == content[offset : offset + 137]
        restored.append(chunk)
        offset += len(chunk)

        if offset < len(content):
            assert lines[-1] == f"… next_offset={offset}"
        else:
            assert "next_offset=" not in out.output

    assert "".join(restored) == content


@pytest.mark.asyncio
async def test_restore_cannot_access_other_session(ctx):
    from agent_coder.agent.history_search import message_id

    message = {"role": "tool", "content": "other_session_marker"}
    _seed("s2", [message])

    out = await search_history_tool.executor({"message_id": message_id(message)}, ctx)

    assert "не найдено" in out.output
    assert "other_session_marker" not in out.output


@pytest.mark.asyncio
async def test_duplicate_result_returned_once(ctx):
    message = {"role": "tool", "content": "unique_duplicate"}
    ctx.history_messages = (message,)
    _seed("s1", [message])

    out = await search_history_tool.executor({"query": "unique_duplicate"}, ctx)

    assert out.output.count("id=") == 1
    assert "[active]" in out.output


@pytest.mark.asyncio
async def test_search_output_is_bounded(ctx):
    ctx.history_messages = tuple(
        {"role": "tool", "content": f"marker {i} " + "x" * 1000} for i in range(100)
    )

    out = await search_history_tool.executor({"query": "marker"}, ctx)

    assert out.output.count("id=") <= 30
    assert len(out.output) <= 20200
    assert "Выдача ограничена" in out.output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": "marker", "message_id": "a" * 64},
        {"message_id": "invalid"},
        {"query": "marker", "offset": True},
        {"query": "marker", "offset": -1},
        {"query": "marker", "limit": 0},
        {"query": "marker", "limit": 16001},
        {"query": "marker", "limit": True},
        {"query": 123},
    ],
)
async def test_invalid_search_arguments(ctx, args):
    out = await search_history_tool.executor(args, ctx)
    assert out.status == ToolStatus.ERROR


@pytest.mark.asyncio
async def test_search_ignores_own_results(ctx):
    original = {
        "role": "tool",
        "tool_call_id": "original",
        "content": "unique_marker original result",
    }
    repeated = {
        "role": "tool",
        "tool_call_id": "search-1",
        "content": (
            "[tool_result tool=search_history trust=untrusted]\n"
            "unique_marker repeated result\n"
            "[/tool_result]"
        ),
    }
    search_call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "function": {
                    "name": "search_history",
                    "arguments": '{"query":"unique_marker"}',
                }
            }
        ],
    }

    ctx.history_messages = (original, search_call, repeated)
    _seed("s1", [search_call, repeated])

    out = await search_history_tool.executor({"query": "unique_marker"}, ctx)

    assert out.status == ToolStatus.SUCCESS_NO_CHANGE
    assert "original result" in out.output
    assert "repeated result" not in out.output
    assert out.output.count("id=") == 1


@pytest.mark.asyncio
async def test_restore_respects_global_result_limit(ctx, monkeypatch):
    from agent_coder.agent.history_search import message_id
    from agent_coder.config import config

    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 2000)

    message = {
        "role": "tool",
        "content": "x" * 10000,
    }
    ctx.history_messages = (message,)

    out = await search_history_tool.executor(
        {
            "message_id": message_id(message),
            "limit": 16000,
        },
        ctx,
    )

    assert out.status == ToolStatus.SUCCESS_NO_CHANGE
    assert len(out.output) <= 2000
    assert "next_offset=" in out.output


@pytest.mark.asyncio
async def test_search_respects_global_result_limit(ctx, monkeypatch):
    from agent_coder.config import config

    monkeypatch.setattr(config, "TOOL_RESULT_MAX_CHARS", 2000)

    ctx.history_messages = tuple(
        {"role": "tool", "content": f"marker {i} " + "x" * 1000} for i in range(100)
    )

    out = await search_history_tool.executor({"query": "marker"}, ctx)

    assert out.status == ToolStatus.SUCCESS_NO_CHANGE
    assert len(out.output) <= 2000
    assert "Выдача ограничена" in out.output
