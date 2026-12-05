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
    assert len(out.output) < 650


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
    # Доступен в PLAN/AUDIT (read_only) и ACT
    assert tool in reg.for_mode(Mode.ACT)
    assert tool in reg.for_mode(Mode.PLAN)
