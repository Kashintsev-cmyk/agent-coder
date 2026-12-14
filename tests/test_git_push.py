from unittest.mock import AsyncMock

import pytest

from agent_coder.tools import build_registry, git
from agent_coder.tools.git import git_push_tool
from agent_coder.tools.registry import ToolContext, ToolStatus


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "status", "call_count"),
    [
        (
            [
                (0, "", ""),
                (0, "master\n", ""),
                (0, "origin\trefs/heads/master\n", ""),
                (0, "Push completed", ""),
            ],
            ToolStatus.SUCCESS_EFFECT_UNKNOWN,
            4,
        ),
        (
            [(0, " M file.py\n", "")],
            ToolStatus.ERROR,
            1,
        ),
        (
            [(128, "", "Not a repository")],
            ToolStatus.ERROR,
            1,
        ),
        (
            [(0, "", ""), (1, "", "")],
            ToolStatus.ERROR,
            2,
        ),
        (
            [(0, "", ""), (0, "master\n", ""), (0, "\t\n", "")],
            ToolStatus.ERROR,
            3,
        ),
        (
            [
                (0, "", ""),
                (0, "master\n", ""),
                (0, "-invalid\trefs/heads/master\n", ""),
            ],
            ToolStatus.ERROR,
            3,
        ),
        (
            [
                (0, "", ""),
                (0, "master\n", ""),
                (0, "origin\trefs/heads/master\n", ""),
                (1, "", "Rejected"),
            ],
            ToolStatus.ERROR,
            4,
        ),
        (
            [
                (0, "", ""),
                (0, "master\n", ""),
                (0, "origin\trefs/heads/master\n", ""),
                (-1, "", "Timeout"),
            ],
            ToolStatus.ERROR,
            4,
        ),
    ],
)
async def test_git_push(monkeypatch, tmp_path, responses, status, call_count):
    runner = AsyncMock(side_effect=responses)
    monkeypatch.setattr(git, "_run_git", runner)

    ctx = ToolContext(workspace=str(tmp_path))
    result = await git_push_tool.executor({}, ctx)

    assert result.status == status
    assert runner.await_count == call_count

    if call_count == 4:
        args = runner.call_args.args[1:]
        assert args == (
            "push",
            "--porcelain",
            "--no-force",
            "--no-follow-tags",
            "--recurse-submodules=no",
            "--",
            "origin",
            "refs/heads/master:refs/heads/master",
        )
        assert result.exit_code == responses[-1][0]


def test_git_push_registration_and_approval():
    tool = build_registry().get("git_push")
    assert tool is git_push_tool
    assert tool.needs_approval({})
    assert not tool.read_only
