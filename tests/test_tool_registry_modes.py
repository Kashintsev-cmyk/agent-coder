from agent_coder.tools import build_registry


def test_run_command_requires_approval_outside_whitelist():
    registry = build_registry()
    tool = registry.get("run_command")
    assert tool is not None

    safe_args = {"command": "pwd"}
    other_args = {"command": "pytest -q tests/test_modes.py"}

    assert not tool.needs_approval(safe_args)
    assert tool.needs_approval(other_args)


def test_write_and_commit_tools_keep_existing_approval_policy():
    registry = build_registry()

    for name in ("write_file", "edit_file", "git_commit"):
        tool = registry.get(name)
        assert tool is not None
        assert tool in registry.all()

    assert not registry.get("write_file").needs_approval({})
    assert not registry.get("edit_file").needs_approval({})
    assert registry.get("git_commit").needs_approval({})


def test_openai_schemas_cover_all_registered_tools():
    registry = build_registry()
    names = {s["function"]["name"] for s in registry.openai_schemas()}
    assert names == {t.name for t in registry.all()}
