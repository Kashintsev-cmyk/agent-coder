"""Dynamic tools must match FunctionDynamicToolSpec of Codex App Server 0.177.4."""

import ast
from pathlib import Path

import agent_coder.codex.client as client_mod

REQUIRED = {"type", "name", "description", "inputSchema"}


def _specs() -> list[dict[str, ast.expr]]:
    tree = ast.parse(Path(client_mod.__file__).read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            spec = {
                k.value: v
                for k, v in zip(node.keys, node.values, strict=True)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
            if "inputSchema" in spec and "name" in spec:
                found.append(spec)
    return found


def test_dynamic_tools_are_function_specs() -> None:
    specs = _specs()
    names = {ast.literal_eval(s["name"]) for s in specs}
    assert names == {"agent_coder_check", "agent_coder_checkpoint"}
    for spec in specs:
        assert spec.keys() >= REQUIRED
        assert ast.literal_eval(spec["type"]) == "function"
