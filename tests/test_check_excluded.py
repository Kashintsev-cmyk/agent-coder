"""Применимость checker определяется содержимым workspace, не именем каталога."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_coder.agent.prompts import Mode
from agent_coder.tools.check_project_standard import _execute
from agent_coder.tools.registry import ToolContext


def _ctx(workspace: str) -> ToolContext:
    return ToolContext(workspace=workspace, mode=Mode.AUDIT)


@pytest.mark.parametrize(
    "name",
    [
        "agent-coder",
        "_shared-dev",
        "_migrations",
        "bot_template",
        "_template",
        "cline-sdk-sdk-v0.0.87",
        "futures_3.0_audit",
        "ordinary-project",
    ],
)
def test_python_project_is_checked_regardless_of_directory_name(
    tmp_path, name: str
) -> None:
    target = tmp_path / name
    target.mkdir()
    (target / "pyproject.toml").write_text("not = [valid toml", encoding="utf-8")

    raw = asyncio.run(_execute({"path": name}, _ctx(str(tmp_path))))
    data = json.loads(raw)

    assert data["score"] == "failures"
    assert any(issue["issue"] == "pyproject_unparseable" for issue in data["issues"])
    assert "reason" not in data


def test_empty_workspace_is_checked_when_checker_is_called(tmp_path) -> None:
    raw = asyncio.run(_execute({"path": "."}, _ctx(str(tmp_path))))
    data = json.loads(raw)

    assert data["score"] == "failures"
    assert any(issue["issue"] == "missing_file" for issue in data["issues"])
