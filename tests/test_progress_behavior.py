"""Behavioral tests for progress detection in AgentLoop."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.session import Session
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage
from agent_coder.tools.registry import ToolExecutionResult, ToolStatus


class _Tool:
    def __init__(
        self,
        name: str,
        executor: Callable[[dict[str, Any], Any], Awaitable[str]],
        *,
        read_only: bool,
        needs_approval: bool = False,
    ) -> None:
        self.name = name
        self.executor = executor
        self.read_only = read_only
        self.requires_approval = needs_approval
        self._needs_approval = needs_approval

    def needs_approval(self, args: dict[str, Any]) -> bool:
        return self._needs_approval


class _Registry:
    def __init__(self, *tools: _Tool) -> None:
        self.tools = {tool.name: tool for tool in tools}

    def openai_schemas(self) -> list[dict[str, Any]]:
        return []

    def get(self, name: str) -> _Tool | None:
        return self.tools.get(name)


class _ScriptedClient:
    def __init__(self, calls: list[ToolCall | None]) -> None:
        self.calls = calls
        self.chat_calls = 0

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ChatResponse:
        self.chat_calls += 1
        call = self.calls[self.chat_calls - 1]
        return ChatResponse(
            message=AssistantMessage(
                content="done" if call is None else "",
                tool_calls=[] if call is None else [call],
            ),
            usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
        )


def _tool_call(name: str, arguments: dict[str, Any], call_id: str = "call") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def _events(*, approved: bool = True) -> LoopEvents:
    async def request_approval(tc: ToolCall) -> bool:
        return approved

    return LoopEvents(
        on_assistant_text=lambda *args: None,
        on_tool_call=lambda *args: None,
        on_tool_result=lambda *args: None,
        on_usage=lambda *args: None,
        on_error=lambda *args: None,
        request_approval=request_approval,
    )


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    calls: list[ToolCall | None],
    registry: _Registry,
    *,
    approved: bool = True,
    no_progress_limit: int = 1,
) -> tuple[Any, _ScriptedClient, Session]:
    monkeypatch.setattr(
        loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", no_progress_limit
    )
    monkeypatch.setattr(loop_mod.config, "MAX_IDENTICAL_CALLS", 10)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)

    session = Session.new(workspace=str(tmp_path), model="m")
    session.messages = [{"role": "system", "content": "S"}]
    client = _ScriptedClient(calls)
    agent_loop = AgentLoop(
        client=client,
        registry=registry,
        session=session,
        events=_events(approved=approved),
    )
    result = await agent_loop.run("test progress")
    return result, client, session


@pytest.mark.asyncio
async def test_distinct_read_paths_are_progress(monkeypatch, tmp_path) -> None:
    async def read_file(args: dict[str, Any], ctx: Any) -> Any:
        return _structured_read(args)

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("read_file", {"path": "src/one.py"}, "first"),
            _tool_call("read_file", {"path": "src/two.py"}, "second"),
            _tool_call("read_file", {"path": "src/three.py"}, "third"),
            None,
        ],
        _Registry(_Tool("read_file", read_file, read_only=True)),
        no_progress_limit=2,
    )

    assert not result.no_progress
    assert client.chat_calls == 4
    assert result.completed


@pytest.mark.asyncio
async def test_repeated_read_path_does_not_count_as_progress(
    monkeypatch, tmp_path
) -> None:
    async def read_file(args: dict[str, Any], ctx: Any) -> Any:
        return _structured_read(args)

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("read_file", {"path": "src/same.py"}, "first"),
            _tool_call("read_file", {"path": "src/same.py"}, "second"),
            _tool_call("read_file", {"path": "src/same.py"}, "third"),
        ],
        _Registry(_Tool("read_file", read_file, read_only=True)),
        no_progress_limit=2,
    )

    assert result.no_progress
    assert client.chat_calls == 3


@pytest.mark.asyncio
async def test_user_rejection_does_not_count_as_progress(monkeypatch, tmp_path) -> None:
    async def write_file(args: dict[str, Any], ctx: Any) -> str:
        return "written"

    result, client, session = await _run(
        monkeypatch,
        tmp_path,
        [_tool_call("write_file", {"path": "src/change.py"})],
        _Registry(
            _Tool("write_file", write_file, read_only=False, needs_approval=True)
        ),
        approved=False,
    )

    assert result.no_progress
    assert client.chat_calls == 1
    assert any(
        message.get("content") == "Отклонено пользователем"
        for message in session.messages
        if message.get("role") == "tool"
    )


@pytest.mark.asyncio
async def test_tool_error_does_not_count_as_progress(monkeypatch, tmp_path) -> None:
    async def fail_write(args: dict[str, Any], ctx: Any) -> str:
        raise RuntimeError("write failed")

    result, client, session = await _run(
        monkeypatch,
        tmp_path,
        [_tool_call("write_file", {"path": "src/change.py"})],
        _Registry(_Tool("write_file", fail_write, read_only=False)),
    )

    assert result.no_progress
    assert client.chat_calls == 1
    assert any(
        str(message.get("content", "")).startswith("Ошибка выполнения инструмента")
        for message in session.messages
        if message.get("role") == "tool"
    )


@pytest.mark.asyncio
async def test_work_state_change_counts_as_progress(monkeypatch, tmp_path) -> None:
    async def update_work_state(args: dict[str, Any], ctx: Any) -> str:
        ctx.work_state.update({"findings+": ["new fact"]})
        return "updated"

    result, client, session = await _run(
        monkeypatch,
        tmp_path,
        [_tool_call("update_work_state", {"patch": {"findings+": ["new fact"]}}), None],
        _Registry(_Tool("update_work_state", update_work_state, read_only=True)),
    )

    assert not result.no_progress
    assert client.chat_calls == 2
    assert session.work_state["findings"] == ["new fact"]


@pytest.mark.asyncio
async def test_limit_result_reports_progress_from_current_wave(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS", 3)

    async def write_file(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        return ToolExecutionResult(
            "changed", ToolStatus.SUCCESS_CHANGED, changed_paths=("src/a.py",)
        )

    async def update_work_state(args: dict[str, Any], ctx: Any) -> str:
        ctx.work_state.update({"findings+": ["new fact"]})
        return "updated"

    async def run_checks(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        return ToolExecutionResult("checks passed", ToolStatus.SUCCESS_NO_CHANGE)

    result, _, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("write_file", {}, "write"),
            _tool_call("update_work_state", {}, "state"),
            _tool_call("run_checks", {}, "checks"),
        ],
        _Registry(
            _Tool("write_file", write_file, read_only=False),
            _Tool("update_work_state", update_work_state, read_only=True),
            _Tool("run_checks", run_checks, read_only=True),
        ),
        no_progress_limit=10,
    )

    assert result.limit_reached
    assert result.files_changed
    assert result.new_work_state_facts
    assert result.successful_checks == 1


@pytest.mark.asyncio
async def test_read_only_limit_resets_after_change_and_work_state_update(
    monkeypatch, tmp_path
) -> None:
    async def read_file(args: dict[str, Any], ctx: Any) -> Any:
        return _structured_read(args)

    async def write_file(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        return ToolExecutionResult("changed", ToolStatus.SUCCESS_CHANGED)

    async def update_work_state(args: dict[str, Any], ctx: Any) -> str:
        ctx.work_state.update({"findings+": ["new fact"]})
        return "updated"

    result, client, session = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("read_file", {"path": "src/one.py"}, "read-1"),
            _tool_call("write_file", {"path": "src/change.py"}, "write"),
            _tool_call("read_file", {"path": "src/two.py"}, "read-2"),
            _tool_call("update_work_state", {"patch": {"findings+": ["new fact"]}}),
            _tool_call("read_file", {"path": "src/three.py"}, "read-3"),
            _tool_call("read_file", {"path": "src/three.py"}, "read-4"),
            _tool_call("read_file", {"path": "src/three.py"}, "read-5"),
        ],
        _Registry(
            _Tool("read_file", read_file, read_only=True),
            _Tool("write_file", write_file, read_only=False),
            _Tool("update_work_state", update_work_state, read_only=True),
        ),
        no_progress_limit=2,
    )

    assert result.no_progress
    assert client.chat_calls == 7
    assert session.work_state["findings"] == ["new fact"]


@pytest.mark.asyncio
async def test_productive_reads_continue_after_file_change(
    monkeypatch, tmp_path
) -> None:
    async def read_file(args: dict[str, Any], ctx: Any) -> Any:
        return _structured_read(args)

    async def write_file(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        return ToolExecutionResult("changed", ToolStatus.SUCCESS_CHANGED)

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("read_file", {"path": "src/one.py"}, "read-1"),
            _tool_call("read_file", {"path": "src/two.py"}, "read-2"),
            _tool_call("write_file", {"path": "src/change.py"}, "write"),
            _tool_call("read_file", {"path": "src/three.py"}, "read-3"),
            _tool_call("read_file", {"path": "src/four.py"}, "read-4"),
            _tool_call("read_file", {"path": "src/five.py"}, "read-5"),
            None,
        ],
        _Registry(
            _Tool("read_file", read_file, read_only=True),
            _Tool("write_file", write_file, read_only=False),
        ),
        no_progress_limit=2,
    )

    assert not result.no_progress
    assert client.chat_calls == 7
    assert result.completed


@pytest.mark.asyncio
async def test_successful_noop_write_is_not_progress(monkeypatch, tmp_path) -> None:
    """Успешный ответ записи без изменения файла не сбрасывает watchdog."""
    path = tmp_path / "unchanged.py"
    path.write_text("original\n", encoding="utf-8")

    async def noop_write(args: dict[str, Any], ctx: Any) -> str:
        return ToolExecutionResult("Файл успешно записан", ToolStatus.SUCCESS_NO_CHANGE)

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("write_file", {"path": str(path)}),
            None,
        ],
        _Registry(_Tool("write_file", noop_write, read_only=False)),
    )

    assert result.no_progress
    assert client.chat_calls == 1
    assert path.read_text(encoding="utf-8") == "original\n"


@pytest.mark.asyncio
async def test_actual_file_change_is_progress(monkeypatch, tmp_path) -> None:
    """Фактическое изменение файла считается прогрессом."""
    path = tmp_path / "changed.py"

    async def write_file(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        path.write_text("changed\n", encoding="utf-8")
        return ToolExecutionResult(
            "Файл успешно записан",
            ToolStatus.SUCCESS_CHANGED,
            changed_paths=(str(path),),
        )

    async def run_checks(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        return ToolExecutionResult("checks ok", ToolStatus.SUCCESS_NO_CHANGE)

    # Изменённый файл нужно проверить до завершения (ACT): run_checks
    # подтверждает проверку, иначе loop запросит ещё один ход модели.
    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("write_file", {"path": str(path)}, "write"),
            _tool_call("run_checks", {}, "checks"),
            None,
        ],
        _Registry(
            _Tool("write_file", write_file, read_only=False),
            _Tool("run_checks", run_checks, read_only=True),
        ),
        # run_checks — чтение в ACT; лимит 3, чтобы одна проверка не остановила цикл.
        no_progress_limit=3,
    )

    assert not result.no_progress
    assert client.chat_calls == 3
    assert path.read_text(encoding="utf-8") == "changed\n"


@pytest.mark.asyncio
async def test_failed_read_does_not_mark_path_as_seen(monkeypatch, tmp_path) -> None:
    calls_made = 0

    async def read_file(args: dict[str, Any], ctx: Any) -> ToolExecutionResult:
        nonlocal calls_made
        calls_made += 1
        if calls_made == 1:
            return ToolExecutionResult("Ошибка чтения", ToolStatus.ERROR)
        return ToolExecutionResult("file contents", ToolStatus.SUCCESS_NO_CHANGE)

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [
            _tool_call("read_file", {"path": "src/a.py"}, "failed"),
            _tool_call("read_file", {"path": "src/a.py"}, "success"),
            None,
        ],
        _Registry(_Tool("read_file", read_file, read_only=True)),
        no_progress_limit=3,
    )

    assert not result.no_progress
    assert client.chat_calls == 3


def _structured_read(args):
    from agent_coder.tools.registry import (
        ReadFragment,
        ToolExecutionResult,
        ToolStatus,
    )

    return ToolExecutionResult(
        "file contents",
        ToolStatus.SUCCESS_NO_CHANGE,
        read_fragments=(ReadFragment(str(args["path"]), 0, 1, "test-content"),),
    )


async def test_large_productive_audit_is_not_interrupted(monkeypatch, tmp_path) -> None:
    async def read_file(args: dict[str, Any], ctx: Any) -> Any:
        return _structured_read(args)

    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS", 150)

    calls = [
        _tool_call(
            "read_file",
            {"path": f"src/module_{i}.py"},
            f"read-{i}",
        )
        for i in range(100)
    ]

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [*calls, None],
        _Registry(_Tool("read_file", read_file, read_only=True)),
        no_progress_limit=2,
    )

    assert result.completed
    assert not result.no_progress
    assert not result.limit_reached
    assert client.chat_calls == 101


@pytest.mark.parametrize("pattern", ["A", "AB", "ABC"])
async def test_agent_loop_detects_repeated_read_cycles(
    monkeypatch, tmp_path, pattern
) -> None:
    async def read_file(args: dict[str, Any], ctx: Any) -> Any:
        return _structured_read(args)

    # _run normally sets the threshold to 10.
    # Supply ten repetitions to exercise the actual loop detector.
    sequence = pattern * 10

    calls = [
        _tool_call(
            "read_file",
            {"path": f"src/{name}.py"},
            f"unique-call-{i}",
        )
        for i, name in enumerate(sequence)
    ]

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [*calls, None],
        _Registry(_Tool("read_file", read_file, read_only=True)),
        no_progress_limit=100,
    )

    assert result.no_progress
    assert not result.completed
    assert client.chat_calls == len(sequence)
    assert f"цикл длиной {len(pattern)}" in result.error_message


@pytest.mark.parametrize(
    "scenario,expected_progress",
    [
        ("empty_search", False),
        ("repeated_fact", False),
        ("new_facts", True),
        ("list_archive_failed", False),
        ("list_archived", True),
    ],
)
async def test_discovery_requires_available_new_information(
    monkeypatch, tmp_path, scenario, expected_progress
) -> None:
    from agent_coder.agent import history_archive

    is_list = scenario.startswith("list_")
    tool_name = "list_files" if is_list else "search"

    if is_list:
        monkeypatch.setattr(loop_mod.config, "TOOL_RESULT_MAX_CHARS", 500)
        monkeypatch.setattr(
            history_archive,
            "append_messages",
            lambda *_args, **_kwargs: int(scenario == "list_archived"),
        )

    async def discover(args, ctx):
        path = args["path"]

        if is_list:
            return ToolExecutionResult(
                path + ":" + "x" * 2000,
                ToolStatus.SUCCESS_NO_CHANGE,
            )

        if scenario == "empty_search":
            facts = ()
        elif scenario == "repeated_fact":
            facts = ("same.py:1:match",)
        else:
            facts = (f"{path}:1:match",)

        return ToolExecutionResult(
            "\\n".join(facts) or "No matches",
            ToolStatus.SUCCESS_NO_CHANGE,
            discovery_facts=facts,
        )

    calls = [
        _tool_call(
            tool_name,
            {"path": f"src/dir_{i}", "query": "match"},
            f"discovery-{i}",
        )
        for i in range(4)
    ]

    result, client, _ = await _run(
        monkeypatch,
        tmp_path,
        [*calls, None],
        _Registry(_Tool(tool_name, discover, read_only=True)),
        no_progress_limit=2,
    )

    assert result.completed is expected_progress
    assert result.no_progress is not expected_progress

    if expected_progress:
        assert client.chat_calls == 5
    elif scenario == "repeated_fact":
        assert client.chat_calls == 3
    else:
        assert client.chat_calls == 2
