"""F3: verification gate проверяет существо, а не имя команды/инструмента."""

from __future__ import annotations

import pytest

from agent_coder.agent.loop import (
    AgentLoop,
    LoopEvents,
    _is_verification_call,
)
from agent_coder.agent.session import Session
from agent_coder.agent.verification import is_verification_command
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage
from agent_coder.tools.registry import ToolExecutionResult, ToolStatus


class _Client:
    def __init__(self, calls: list[tuple[str, dict] | None]) -> None:
        self.calls = calls
        self.index = 0

    async def chat(self, messages, **kwargs):
        call = self.calls[self.index]
        self.index += 1
        tool_calls = (
            [ToolCall(id=f"call-{self.index}", name=call[0], arguments=call[1])]
            if call
            else []
        )
        return ChatResponse(
            message=AssistantMessage(content="готово", tool_calls=tool_calls),
            usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
        )


class _Registry:
    def openai_schemas(self):
        return []

    def get(self, name):
        if name not in {"edit_file", "run_checks"}:
            return None

        class _Tool:
            read_only = name == "run_checks"
            requires_approval = False

            def needs_approval(self, args):
                return False

            async def executor(self, args, ctx):
                if name == "edit_file":
                    return ToolExecutionResult(
                        "updated",
                        ToolStatus.SUCCESS_CHANGED,
                        changed_paths=("src/example.py",),
                    )
                return ToolExecutionResult(
                    "checks done", ToolStatus.SUCCESS_NO_CHANGE, exit_code=0
                )

        return _Tool()


def _events() -> LoopEvents:
    async def request_approval(tc):
        return True

    return LoopEvents(
        on_assistant_text=lambda *a: None,
        on_tool_call=lambda *a: None,
        on_tool_result=lambda *a: None,
        on_usage=lambda *a: None,
        on_error=lambda *a: None,
        request_approval=request_approval,
    )


def _session(workspace: str = "/tmp") -> Session:
    session = Session.new(
        workspace=(_LOOP_TEST_WORKSPACE if workspace == "/tmp" else workspace),
        model="test",
    )
    session.messages = [{"role": "system", "content": "system"}]
    return session


@pytest.mark.parametrize(
    "command",
    [
        "pytest --co",
        "pytest --collect-only",
        "pytest --setup-plan",
        "pytest --fixtures",
        "pytest --markers",
        "pytest --help",
        "pytest -h",
        "ruff check --help",
        "ruff --version",
        "pytest -V",
    ],
)
def test_non_verification_flags_are_not_counted(command: str) -> None:
    assert is_verification_command(command) is False


@pytest.mark.parametrize(
    "command",
    ["pytest -q", "pytest -q tests/test_x.py", "ruff check .", "mypy agent_coder"],
)
def test_real_verification_commands_are_counted(command: str) -> None:
    assert is_verification_command(command) is True


def test_check_project_standard_is_not_a_verification_call() -> None:
    call = ToolCall(id="c1", name="check_project_standard", arguments={"path": "."})
    assert _is_verification_call(call, "") is False


def test_run_checks_and_pytest_are_verification_calls() -> None:
    assert _is_verification_call(ToolCall(id="c1", name="run_checks", arguments={}), "")
    assert _is_verification_call(
        ToolCall(id="c2", name="run_command", arguments={"command": "pytest -q"}), ""
    )


@pytest.mark.asyncio
async def test_check_before_mutation_does_not_close_the_gate() -> None:
    """Проверка, прогнанная до правки, не доказывает ничего про новый код."""
    session = _session()
    client = _Client(
        [
            ("run_checks", {}),  # проверка на ещё не изменённом дереве
            ("edit_file", {}),  # мутация обнуляет её результат
            None,  # не засчитывается: нужна свежая проверка
            ("run_checks", {}),  # свежая проверка после мутации
            None,  # задача закрывается
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код")

    assert not result.no_progress
    assert client.index == 5
    assert session.task_state == {}
    assert any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
