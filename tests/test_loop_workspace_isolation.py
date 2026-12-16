"""AgentLoop test sessions must not compete for the global /tmp lock."""

import ast
from pathlib import Path


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def test_loop_sessions_do_not_use_global_tmp():
    failures = []
    for path in sorted(Path(__file__).parent.rglob("test_*.py")):
        nodes = list(ast.walk(ast.parse(path.read_bytes())))
        if not any(
            isinstance(node, ast.Call) and _name(node.func) == "AgentLoop"
            for node in nodes
        ):
            continue
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            if not (
                _name(node.func) == "Session"
                or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "new"
                    and _name(node.func.value) == "Session"
                )
            ):
                continue
            for kw in node.keywords:
                if (
                    kw.arg == "workspace"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value == "/tmp"
                ):
                    failures.append(f"{path.name}:{kw.value.lineno}")
    assert not failures, "Use a per-test tmp_path: " + ", ".join(failures)
