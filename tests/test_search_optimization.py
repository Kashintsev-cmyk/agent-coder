"""Поведение параметров контекста и лимита инструмента search."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_coder.agent.prompts import Mode
from agent_coder.tools.registry import ToolContext
from agent_coder.tools.search import _execute


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(workspace=str(tmp_path), mode=Mode.PLAN)


@pytest.mark.asyncio
async def test_max_results_is_global_across_files(
    ctx: ToolContext, tmp_path: Path
) -> None:
    (tmp_path / "a.txt").write_text("hit one\nhit two\nhit three\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("hit four\nhit five\n", encoding="utf-8")

    output = await _execute({"query": "hit", "max_results": 2}, ctx)

    assert output.count(":hit") == 2
    assert "общий лимит max_results" in output


@pytest.mark.asyncio
async def test_context_returns_surrounding_lines(
    ctx: ToolContext, tmp_path: Path
) -> None:
    (tmp_path / "sample.txt").write_text("before\nneedle\nafter\n", encoding="utf-8")

    output = await _execute({"query": "needle", "context": 1}, ctx)

    assert "sample.txt-1-before" in output
    assert "sample.txt:2:needle" in output
    assert "sample.txt-3-after" in output


@pytest.mark.asyncio
async def test_count_only_returns_per_file_counts(
    ctx: ToolContext, tmp_path: Path
) -> None:
    (tmp_path / "sample.txt").write_text("needle\nneedle\nother\n", encoding="utf-8")

    output = await _execute({"query": "needle", "count_only": True}, ctx)

    assert "sample.txt:2" in output
    assert "needle" not in output
