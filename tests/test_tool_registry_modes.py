from agent_coder.agent.modes import Mode
from agent_coder.tools import build_registry


def test_plan_allows_run_command_and_requires_approval_outside_whitelist():
    registry = build_registry()
    tool = registry.get("run_command")
    assert tool is not None

    safe_args = {"command": "pwd"}
    other_args = {"command": "pytest -q tests/test_modes.py"}

    assert registry.is_call_allowed(Mode.PLAN, tool, safe_args)
    assert not tool.needs_approval(safe_args)

    assert registry.is_call_allowed(Mode.PLAN, tool, other_args)
    assert tool.needs_approval(other_args)


def test_plan_still_blocks_write_and_commit_tools():
    registry = build_registry()

    for name in ("write_file", "edit_file", "git_commit"):
        tool = registry.get(name)
        assert tool is not None
        assert not registry.is_call_allowed(Mode.PLAN, tool, {})
