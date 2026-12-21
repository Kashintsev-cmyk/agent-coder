"""Codex must be told how to test and commit instead of requesting escalation."""

import ast
from pathlib import Path

import agent_coder.codex.client as client_mod
from agent_coder.codex.protocol import developer_rules


def test_managed_rules_route_tests_and_commits_through_tools() -> None:
    text = developer_rules(True)
    assert "agent_coder_check" in text
    assert "agent_coder_checkpoint" in text
    assert "Never request sandbox escalation" in text
    assert "Never push or merge" in text


def test_unmanaged_rules_explain_isolation_instead_of_escalation() -> None:
    text = developer_rules(False)
    assert "no agent_coder_check" in text
    assert "never request them" in text
    assert "/isolate" in text and "/autonomy" in text
    assert "Never push or merge" in text


def test_stream_sends_rules_on_every_turn() -> None:
    tree = ast.parse(Path(client_mod.__file__).read_text(encoding="utf-8"))
    targets = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(t, ast.Subscript)
            and isinstance(t.slice, ast.Constant)
            and t.slice.value == "developerInstructions"
            for t in node.targets
        )
    ]
    assert len(targets) == 1
    # Instructions are assigned on every turn, with capabilities
    # selected according to whether dynamic tools can be declared.
    expression = ast.unparse(targets[0])
    assert "developer_rules" in expression
    assert "dynamic_tools=resume is None" in expression


def test_managed_resume_rules_do_not_claim_dynamic_tools() -> None:
    text = developer_rules(True, dynamic_tools=False)
    assert "does not accept dynamic tool declarations" in text
    assert "Do not assume agent_coder_check" in text
    assert "Never run pytest or ruff in shell" in text
    assert "Never push or merge" in text
