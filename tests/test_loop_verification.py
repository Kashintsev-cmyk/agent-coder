"""ACT must verify changed files before closing a task."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from openai import AsyncOpenAI

from agent_coder.agent import compression
from agent_coder.agent.loop import (
    AgentLoop,
    LoopEvents,
    _is_verification_call,
    summarize_result,
)
from agent_coder.agent.session import Session
from agent_coder.agent.verification import needs_verification
from agent_coder.config import config
from agent_coder.llm.client import LLMClient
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
    def __init__(
        self,
        check_status: ToolStatus = ToolStatus.SUCCESS_NO_CHANGE,
        command_status: ToolStatus = ToolStatus.SUCCESS_NO_CHANGE,
        command_exit_code: int = 0,
        command_mutates: bool = False,
        commit_mutates: bool = False,
        edit_path: str = "src/example.py",
    ) -> None:
        self.check_status = check_status
        self.command_status = command_status
        self.command_exit_code = command_exit_code
        self.command_mutates = command_mutates
        self.commit_mutates = commit_mutates
        self.edit_path = edit_path

    def openai_schemas(self):
        return []

    def get(self, name):
        if name not in {
            "edit_file",
            "run_checks",
            "run_command",
            "git_commit",
            "git_add",
        }:
            return None
        registry = self

        class _Tool:
            read_only = name == "run_checks"
            requires_approval = False

            def needs_approval(self, args):
                return False

            async def executor(self, args, ctx):
                if name == "edit_file":
                    path = args.get("path", registry.edit_path)
                    return ToolExecutionResult(
                        "updated",
                        ToolStatus.SUCCESS_CHANGED,
                        changed_paths=(path,),
                    )
                if name == "run_checks":
                    return ToolExecutionResult(
                        "checks done",
                        registry.check_status,
                        exit_code=(
                            None
                            if registry.check_status == ToolStatus.SUCCESS_NO_CHANGE
                            else 1
                        ),
                    )
                if name == "git_add":
                    return ToolExecutionResult(
                        "added",
                        ToolStatus.SUCCESS_CHANGED,
                        changed_paths=("src/example.py",),
                    )
                if name == "git_commit":
                    if registry.commit_mutates:
                        path = Path(ctx.workspace) / "src" / "hook_changed.py"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("changed by hook", encoding="utf-8")
                    return ToolExecutionResult(
                        "commit done",
                        ToolStatus.SUCCESS_CHANGED,
                        changed_paths=("src/example.py",),
                    )
                if registry.command_mutates:
                    path = Path(ctx.workspace) / "src" / "shell_changed.py"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("changed", encoding="utf-8")
                return ToolExecutionResult(
                    "command done",
                    registry.command_status,
                    exit_code=registry.command_exit_code,
                )

        return _Tool()

    def is_call_allowed(self, tool, args):
        return True


def _events() -> LoopEvents:
    async def request_approval(tc):
        return True

    return LoopEvents(
        on_assistant_text=lambda *args: None,
        on_tool_call=lambda *args: None,
        on_tool_result=lambda *args: None,
        on_usage=lambda *args: None,
        on_error=lambda *args: None,
        request_approval=request_approval,
    )


def _session(workspace: str = "/tmp") -> Session:
    session = Session.new(
        workspace=(_LOOP_TEST_WORKSPACE if workspace == "/tmp" else workspace),
        model="test",
    )
    session.messages = [{"role": "system", "content": "system"}]
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_error", [False, True])
async def test_offline_llm_accounting(tmp_path, monkeypatch, terminal_error):
    session = _session(str(tmp_path))
    # Тестируем учёт LLM-вызовов независимо от production-политики.
    monkeypatch.setattr(
        compression._models,
        "SUMMARY_MODELS",
        {session.model: session.model},
    )
    for i in range(14):
        session.add_message({"role": "user", "content": f"Question {i}"})
        session.add_message({"role": "assistant", "content": f"Answer {i}"})

    monkeypatch.setattr(config, "MAX_RETRIES", 2)

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        if len(requests) == 2 or (terminal_error and len(requests) == 3):
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        assert len(requests) in (1, 3)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Ответ"}}]}
        )

    client = LLMClient()
    async with AsyncOpenAI(
        api_key="test",
        base_url="https://test.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as sdk:
        client._client = sdk
        assert await compression.compress(session, client) is not None
        result = await AgentLoop(
            client=client, registry=_Registry(), session=session, events=_events()
        ).run("ответь без инструментов")

    assert result.completed is not terminal_error
    if terminal_error:
        assert result.error_message
    assert client.calls == {"loop": 1, "compress": 1}
    assert client.attempts == {"loop": 2, "compress": 1}
    assert len(requests) == sum(client.attempts.values())
    # Ретрай повторяет запрос: нет переключения модели или тарифа.
    assert requests[1] == requests[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario, expected_tools, expected_calls",
    [
        ("baseline", ["edit_file", "run_command"], 2),
        ("success", ["edit_file", "run_command"], 1),
        ("failed_check", ["edit_file", "run_command", "run_command"], 3),
        ("wrong_criterion", ["edit_file", "run_command"], 3),
        ("denied_edit", [], 2),
        ("denied_check", ["edit_file"], 3),
    ],
)
async def test_local_verified_report(
    tmp_path, scenario, expected_tools, expected_calls
):
    session = _session(str(tmp_path))
    batch = [
        ToolCall(id="edit", name="edit_file", arguments={"path": "src/example.py"}),
        ToolCall(
            id="check", name="run_command", arguments={"command": "pytest tests/t.py"}
        ),
    ]
    received = []
    approved = []
    executed = []
    texts = []

    class Registry(_Registry):
        def get(self, name):
            tool = super().get(name)
            if tool is None:
                return None
            execute = tool.executor

            async def tracked(args, ctx):
                executed.append(name)
                if scenario == "failed_check" and executed == [
                    "edit_file",
                    "run_command",
                ]:
                    return ToolExecutionResult(
                        "assertion failed", ToolStatus.ERROR, exit_code=1
                    )
                return await execute(args, ctx)

            tool.executor = tracked
            tool.needs_approval = lambda args: True
            return tool

    class Client:
        async def chat(self, messages, **kwargs):
            received.append(list(messages))
            index = len(received)
            if index == 1:
                content = (
                    "Промежуточный текст"
                    if scenario == "baseline"
                    else "[LOCAL_VERIFIED_REPORT]"
                )
                calls = batch
            elif index == 2 and scenario == "failed_check":
                content = ""
                calls = [
                    ToolCall(
                        id="retry", name="run_command", arguments=batch[-1].arguments
                    )
                ]
            else:
                content, calls = "Ответ модели", []
            return ChatResponse(
                message=AssistantMessage(content=content, tool_calls=calls),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    async def approve(call):
        approved.append(call.name)
        return not (
            (scenario == "denied_edit" and call.name == "edit_file")
            or (scenario == "denied_check" and call.name == "run_command")
        )

    events = _events()
    events.request_approval = approve
    events.on_assistant_text = texts.append
    task = "исправь код"
    if scenario == "wrong_criterion":
        task += "\nКритерий проверки: `pytest tests/other.py`"
    result = await AgentLoop(
        client=Client(), registry=Registry(), session=session, events=events
    ).run(task)

    assert len(received) == expected_calls
    assert executed == expected_tools
    assert approved[:1] == ["edit_file"]
    if scenario != "denied_edit":
        assert approved[1] == "run_command"
    if scenario == "success":
        assert (
            result.completed
            and result.verification_required
            and result.verification_passed
        )
        assert result.changed_paths == ("src/example.py",)
        assert "pytest tests/t.py (код 0)" in result.final_text
        assert texts == [result.final_text]
        assert session.messages[-1]["content"] == result.final_text
    else:
        assert not any("Проверка прошла:" in text for text in texts)
    if scenario == "failed_check":
        assert any(
            msg.get("tool_call_id") == "check" and "assertion failed" in msg["content"]
            for msg in received[1]
        )
    if scenario == "denied_check":
        assert not result.completed
    if scenario == "denied_edit":
        assert any("Пропущено:" in msg.get("content", "") for msg in received[1])


@pytest.mark.asyncio
async def test_local_report_resume_after_cancelled_approval(tmp_path):
    session = _session(str(tmp_path))
    edits = []

    class Client:
        async def chat(self, messages, **kwargs):
            return ChatResponse(
                message=AssistantMessage(
                    content="[LOCAL_VERIFIED_REPORT]",
                    tool_calls=[
                        ToolCall(id="edit", name="edit_file", arguments={}),
                        ToolCall(
                            id="check",
                            name="run_command",
                            arguments={"command": "pytest"},
                        ),
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    class Registry(_Registry):
        def get(self, name):
            tool = super().get(name)
            if name == "edit_file":
                execute = tool.executor

                async def track_edit(args, ctx):
                    edits.append(name)
                    return await execute(args, ctx)

                tool.executor = track_edit
            if name == "run_command":
                tool.needs_approval = lambda args: True
            return tool

    async def interrupt(call):
        assert call.id == "check"
        raise asyncio.CancelledError

    events = _events()
    events.request_approval = interrupt
    registry = Registry()
    with pytest.raises(asyncio.CancelledError):
        await AgentLoop(
            client=Client(), registry=registry, session=session, events=events
        ).run("исправь код")

    saved = Session.load(session.id)
    assert saved is not None
    assert saved.task_state["changed_paths"] == ["src/example.py"]
    assert not saved.task_state["verification_passed"]
    result = await AgentLoop(
        client=_Client([("run_command", {"command": "pytest"}), None]),
        registry=registry,
        session=saved,
        events=_events(),
    ).run("продолжай", continuation=True)
    assert edits == ["edit_file"]
    assert result.completed and result.verification_passed


@pytest.mark.asyncio
async def test_changed_files_need_successful_verification(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            None,  # rejected as final until verification is run
            ("run_checks", {}),
            None,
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
    assert session.task_state == {}
    assert client.index == 4
    assert any(
        "src/example.py" in str(message.get("content", ""))
        and "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.asyncio
async def test_commit_after_successful_check_does_not_require_reverification(
    tmp_path,
) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_checks", {}),
            ("git_commit", {}),
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код, проверь и закоммить")

    assert not result.no_progress
    assert session.task_state == {}
    assert client.index == 4
    assert any("commit done" in str(m.get("content", "")) for m in session.messages)
    assert not any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.asyncio
async def test_git_add_after_successful_check_does_not_require_reverification(
    tmp_path,
) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_checks", {}),
            ("git_add", {}),
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код, проверь и добавь в индекс")

    assert not result.no_progress
    assert client.index == 4
    assert not any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.asyncio
async def test_commit_hook_workspace_mutation_requires_reverification(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_checks", {}),
            ("git_commit", {}),
            None,
            ("run_checks", {}),
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(commit_mutates=True),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код, проверь и закоммить")

    assert not result.no_progress
    assert session.task_state == {}
    assert client.index == 6
    assert (tmp_path / "src" / "hook_changed.py").exists()
    assert any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.asyncio
async def test_failed_check_does_not_close_changed_task(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_checks", {}),
            None,
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(check_status=ToolStatus.ERROR),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код")

    assert result.no_progress
    assert "src/example.py" in result.error_message
    assert session.task_state["changed_paths"] == ["src/example.py"]
    assert session.task_state["verification_passed"] is False


@pytest.mark.asyncio
async def test_task_without_file_changes_needs_no_verification(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client([None])
    loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=session,
        events=_events(),
    )

    result = await loop.run("объясни этот код")

    assert not result.no_progress
    assert session.task_state == {}
    assert client.index == 1


@pytest.mark.asyncio
async def test_documentation_changes_do_not_require_code_verification(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client([("edit_file", {}), None])
    loop = AgentLoop(
        client=client,
        registry=_Registry(edit_path="ARCH_V2.md"),
        session=session,
        events=_events(),
    )

    result = await loop.run("обнови roadmap")

    assert not result.no_progress
    assert session.task_state == {}
    assert client.index == 2
    assert not any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [("echo pytest", False), ("pytest -q", True)],
)
def test_verification_command_classification(command: str, expected: bool) -> None:
    call = ToolCall(id="check", name="run_command", arguments={"command": command})

    assert _is_verification_call(call, "запусти pytest -q") is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        # A44: рантайм-артефакты не требуют проверки кода
        ("data/market_cache/moex_prices.json", False),
        ("data/state/capital.json", False),
        ("db/trading.db", False),
        ("logs/trading.log", False),
        # документация
        ("ARCH_V2.md", False),
        # код и конфигурация сборки
        ("agent_coder/agent/loop.py", True),
        ("src/app.ts", True),
        ("pyproject.toml", True),
        ("requirements-dev.in", True),
        (".github/workflows/ci.yml", True),
    ],
)
def test_needs_verification_classifies_paths(path: str, expected: bool) -> None:
    assert needs_verification(path) is expected


def test_verification_exclude_paths_is_escape_hatch(monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_coder.agent.verification.config.VERIFICATION_EXCLUDE_PATHS",
        ["agent_coder/templates"],
    )

    assert not needs_verification("agent_coder/templates/pyproject-snippet.toml")
    assert needs_verification("agent_coder/agent/loop.py")


def test_summarize_result_reports_outcome_explicitly() -> None:
    from agent_coder.agent.loop import LoopResult

    completed = LoopResult(
        iterations_used=4,
        completed=True,
        files_changed=True,
        changed_paths=("agent_coder/agent/loop.py",),
        verification_required=True,
        verification_passed=True,
        successful_checks=1,
    )
    summary = summarize_result(completed)
    assert "задача завершена" in summary
    assert "изменено файлов: 1" in summary
    assert "проверка пройдена" in summary

    runtime_only = LoopResult(
        completed=True, files_changed=True, changed_paths=("logs/trading.log",)
    )
    assert "проверка не требовалась" in summarize_result(runtime_only)

    unfinished = LoopResult(limit_reached=True, files_changed=True)
    assert "задача не завершена" in summarize_result(unfinished)


def test_explicit_criterion_requires_exact_command() -> None:
    request = "Критерий проверки: `custom-check --strict`"
    exact = ToolCall(
        id="check", name="run_command", arguments={"command": "custom-check --strict"}
    )
    wrapper = ToolCall(
        id="wrapper",
        name="run_command",
        arguments={"command": "echo custom-check --strict"},
    )

    assert _is_verification_call(exact, request)
    assert not _is_verification_call(wrapper, request)


@pytest.mark.asyncio
async def test_nonzero_exit_code_does_not_verify_changed_files(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_command", {"command": "pytest -q"}),
            None,
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(command_exit_code=1),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код")

    assert result.no_progress
    assert session.task_state["verification_passed"] is False


@pytest.mark.asyncio
async def test_explicit_criterion_can_verify_when_exact_command_succeeds(
    tmp_path,
) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_command", {"command": "custom-check --strict"}),
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код. Критерий проверки: `custom-check --strict`")

    assert not result.no_progress
    assert session.task_state == {}


@pytest.mark.asyncio
async def test_explicit_criterion_with_nonzero_exit_code_does_not_verify(
    tmp_path,
) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("edit_file", {}),
            ("run_command", {"command": "custom-check --strict"}),
            None,
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(command_exit_code=1),
        session=session,
        events=_events(),
    )

    result = await loop.run("исправь код. Критерий проверки: `custom-check --strict`")

    assert result.no_progress
    assert session.task_state["verification_passed"] is False


@pytest.mark.asyncio
async def test_run_command_workspace_mutation_requires_verification(tmp_path) -> None:
    session = _session(str(tmp_path))
    client = _Client(
        [
            ("run_command", {"command": "custom-mutate"}),
            None,
            None,
        ]
    )
    loop = AgentLoop(
        client=client,
        registry=_Registry(
            command_status=ToolStatus.SUCCESS_EFFECT_UNKNOWN,
            command_mutates=True,
        ),
        session=session,
        events=_events(),
    )

    result = await loop.run("выполни команду")

    assert result.no_progress
    assert session.task_state["changed_paths"] == ["src/shell_changed.py"]
    assert session.task_state["possible_mutation"] is False
    assert any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.asyncio
async def test_run_command_without_workspace_mutation_needs_no_verification(
    tmp_path,
) -> None:
    session = _session(str(tmp_path))
    client = _Client([("run_command", {"command": "custom-noop"}), None])
    loop = AgentLoop(
        client=client,
        registry=_Registry(command_status=ToolStatus.SUCCESS_EFFECT_UNKNOWN),
        session=session,
        events=_events(),
    )

    result = await loop.run("выполни команду")

    assert not result.no_progress
    assert session.task_state == {}
    assert not any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )


@pytest.mark.asyncio
async def test_runtime_artifacts_do_not_require_verification(tmp_path) -> None:
    """A44: прогон, писавший в data/db/logs, не должен требовать pytest."""

    class _RuntimeRegistry(_Registry):
        def get(self, name):
            if name != "run_command":
                return super().get(name)

            class _Tool:
                read_only = False
                needs_approval = staticmethod(lambda args: False)

                async def executor(self, args, ctx):
                    for rel in (
                        "data/market_cache/moex_prices.json",
                        "db/trading.db",
                        "logs/trading.log",
                    ):
                        path = Path(ctx.workspace) / rel
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("artifact", encoding="utf-8")
                    return ToolExecutionResult(
                        "command done",
                        ToolStatus.SUCCESS_EFFECT_UNKNOWN,
                        exit_code=0,
                    )

            return _Tool()

    session = _session(str(tmp_path))
    client = _Client([("run_command", {"command": "custom-run"}), None])
    loop = AgentLoop(
        client=client,
        registry=_RuntimeRegistry(),
        session=session,
        events=_events(),
    )

    result = await loop.run("запусти прогон")

    assert result.completed
    assert result.verification_required is False
    assert session.task_state == {}
    assert set(result.changed_paths) == {
        "data/market_cache/moex_prices.json",
        "db/trading.db",
        "logs/trading.log",
    }
    assert not any(
        "ПРОВЕРКА ИЗМЕНЕНИЙ" in str(message.get("content", ""))
        for message in session.messages
    )
    assert "задача завершена" in summarize_result(result)


@pytest.mark.asyncio
async def test_unverified_final_text_is_not_emitted_to_user(tmp_path) -> None:
    session = _session(str(tmp_path))
    shown_texts: list[str] = []
    events = _events()
    events.on_assistant_text = shown_texts.append

    responses = [
        ("edit_file", "", "updated"),
        (None, "Исправления завершены.", ""),
        ("run_checks", "", "checks done"),
        (None, "Исправления внесены и проверены.", ""),
    ]

    class _SequenceClient:
        def __init__(self) -> None:
            self.index = 0

        async def chat(self, messages, **kwargs):
            name, content, _ = responses[self.index]
            self.index += 1
            tool_calls = (
                [ToolCall(id=f"call-{self.index}", name=name, arguments={})]
                if name
                else []
            )
            return ChatResponse(
                message=AssistantMessage(content=content, tool_calls=tool_calls),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    loop = AgentLoop(
        client=_SequenceClient(),
        registry=_Registry(),
        session=session,
        events=events,
    )

    result = await loop.run("исправь код")

    assert not result.no_progress
    assert shown_texts == ["Исправления внесены и проверены."]


@pytest.mark.asyncio
async def test_safe_run_command_skips_workspace_snapshots(
    monkeypatch, tmp_path
) -> None:
    from agent_coder.tools.run_command import _is_safe_command

    snapshots: list[str] = []

    def record_snapshot(workspace):
        snapshots.append(str(workspace))
        return {}

    monkeypatch.setattr(
        "agent_coder.agent.tool_execution._workspace_snapshot",
        record_snapshot,
    )

    async def execute(args, ctx):
        return ToolExecutionResult(
            "read-only command done",
            ToolStatus.SUCCESS_NO_CHANGE,
            exit_code=0,
        )

    class _SafeCommand:
        read_only = False
        is_safe_call = staticmethod(_is_safe_command)
        executor = staticmethod(execute)

    loop = AgentLoop(
        client=_Client([]),
        registry=_Registry(),
        session=_session(str(tmp_path)),
        events=_events(),
    )

    outcome = await loop._execute_tool(
        ToolCall(
            id="safe-command",
            name="run_command",
            arguments={"command": "git status --short"},
        ),
        _SafeCommand(),
    )

    assert outcome.status == ToolStatus.SUCCESS_NO_CHANGE
    assert snapshots == []


@pytest.mark.parametrize("classifier_raises", [False, True])
@pytest.mark.asyncio
async def test_untrusted_run_command_keeps_workspace_snapshots(
    monkeypatch, tmp_path, classifier_raises: bool
) -> None:
    from agent_coder.llm.types import ToolCall

    snapshots: list[str] = []

    def record_snapshot(workspace):
        snapshots.append(str(workspace))
        return {}

    monkeypatch.setattr(
        "agent_coder.agent.tool_execution._workspace_snapshot",
        record_snapshot,
    )

    async def execute(args, ctx):
        return ToolExecutionResult(
            "command completed",
            ToolStatus.SUCCESS_EFFECT_UNKNOWN,
            exit_code=0,
        )

    def classify(args):
        if classifier_raises:
            raise RuntimeError("classifier failed")
        return False

    class _UntrustedCommand:
        read_only = False
        is_safe_call = staticmethod(classify)
        executor = staticmethod(execute)

    loop = AgentLoop(
        client=_Client([]),
        registry=_Registry(),
        session=_session(str(tmp_path)),
        events=_events(),
    )

    outcome = await loop._execute_tool(
        ToolCall(
            id="untrusted-command",
            name="run_command",
            arguments={"command": "some command"},
        ),
        _UntrustedCommand(),
    )

    assert outcome.status == ToolStatus.SUCCESS_EFFECT_UNKNOWN
    assert snapshots == [str(tmp_path), str(tmp_path)]


@pytest.mark.asyncio
async def test_invalid_tool_arguments_are_not_executed(tmp_path):
    class _NeverRun:
        async def executor(self, args, ctx):
            raise AssertionError("invalid call must not execute")

    class _InvalidRegistry(_Registry):
        def get(self, name):
            return _NeverRun()

    loop = AgentLoop(
        client=_Client([]),
        registry=_InvalidRegistry(),
        session=_session(str(tmp_path)),
        events=_events(),
    )
    outcome, _ = await loop._handle_tool_call(
        ToolCall(id="invalid", name="run_checks", argument_error="invalid arguments")
    )
    assert outcome.status == ToolStatus.ERROR
    assert "invalid arguments" in outcome.output


@pytest.mark.asyncio
async def test_tool_call_log_contains_safe_repeat_diagnostics(caplog, tmp_path) -> None:
    import hashlib
    import logging

    command = "ruff check src/example.py OPENAI_API_KEY=sk-abcdefghijklmnop"
    secret = "sk-abcdefghijklmnop"
    secret_output = "SECRET_OUTPUT_DO_NOT_LOG"

    class _LoggedCommand:
        read_only = False
        is_safe_call = staticmethod(lambda args: True)

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return ToolExecutionResult(
                secret_output,
                ToolStatus.SUCCESS_NO_CHANGE,
                exit_code=0,
                changed_paths=("data/state.json",),
            )

    class _CommandRegistry(_Registry):
        def get(self, name):
            if name == "run_command":
                return _LoggedCommand()
            return super().get(name)

    session = _session(str(tmp_path))
    loop = AgentLoop(
        client=_Client([]),
        registry=_CommandRegistry(),
        session=session,
        events=_events(),
    )
    call = ToolCall(
        id="diagnostic-call",
        name="run_command",
        arguments={"command": command},
    )

    with caplog.at_level(logging.INFO, logger="agent_coder.agent.loop"):
        await loop._handle_tool_call(call)
        await loop._handle_tool_call(call)

    from agent_coder.log_safety import mask_secrets

    fingerprint = hashlib.sha256(mask_secrets(command).encode()).hexdigest()[:16]
    assert caplog.text.count(f"command_fingerprint={fingerprint}") == 2
    assert "timestamp_ns=" in caplog.text
    assert "changed_paths=('data/state.json',)" in caplog.text
    assert "session_id=" in caplog.text
    assert "call_id=diagnostic-call" in caplog.text
    assert "tool=run_command" in caplog.text
    assert "status=success_no_change" in caplog.text
    assert "exit_code=0" in caplog.text
    assert "duration_ms=" in caplog.text
    assert secret not in caplog.text
    assert secret_output not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario, expected_calls",
    [
        ("success", 2),
        ("without_marker", 3),
        ("failed_check", 4),
        ("without_edits", 2),
        ("wrong_criterion", 4),
        ("mutating_check", 4),
    ],
)
async def test_local_report_after_previous_edits(tmp_path, scenario, expected_calls):
    session = _session(str(tmp_path))
    received = []
    texts = []

    class Client:
        async def chat(self, messages, **kwargs):
            received.append(list(messages))
            index = len(received)
            content = ""
            calls = []

            if index == 1 and scenario != "without_edits":
                calls = [
                    ToolCall(
                        id="edit",
                        name="edit_file",
                        arguments={"path": "src/example.py"},
                    )
                ]
            elif index == (1 if scenario == "without_edits" else 2):
                if scenario != "without_marker":
                    content = "[LOCAL_VERIFIED_REPORT]"
                calls = [
                    ToolCall(
                        id="check",
                        name="run_command",
                        arguments={"command": "pytest tests/t.py"},
                    )
                ]
            else:
                content = "Ответ модели"

            return ChatResponse(
                message=AssistantMessage(
                    content=content,
                    tool_calls=calls,
                ),
                usage=Usage(
                    input_tokens=10,
                    output_tokens=5,
                    cost=0.0,
                ),
            )

    events = _events()
    events.on_assistant_text = texts.append

    registry = _Registry(
        command_status=(
            ToolStatus.ERROR
            if scenario == "failed_check"
            else ToolStatus.SUCCESS_NO_CHANGE
        ),
        command_exit_code=(1 if scenario == "failed_check" else 0),
        command_mutates=scenario == "mutating_check",
    )

    task = "исправь код"
    if scenario == "wrong_criterion":
        task += "\nКритерий проверки: `pytest tests/other.py`"

    result = await AgentLoop(
        client=Client(),
        registry=registry,
        session=session,
        events=events,
    ).run(task)

    assert len(received) == expected_calls

    if scenario == "success":
        assert result.completed
        assert result.verification_required
        assert result.verification_passed
        assert "pytest tests/t.py (код 0)" in result.final_text
        assert session.messages[-1]["content"] == result.final_text
    else:
        assert not any("Проверка прошла:" in text for text in texts)

    if scenario in {
        "failed_check",
        "wrong_criterion",
        "mutating_check",
    }:
        assert not result.completed
        assert not result.verification_passed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario, expected_calls",
    [
        ("success", 1),
        ("error", 2),
        ("denied", 2),
        ("mutation", 2),
        ("unknown_mutation", 2),
        ("compound", 2),
        ("no_marker", 2),
        ("nonzero_exit", 2),
    ],
)
async def test_local_push_report(tmp_path, scenario, expected_calls):
    from dataclasses import replace

    from agent_coder.tools.git import git_push_tool

    session = _session(str(tmp_path))
    received = []
    approved = []
    executed = []
    texts = []

    async def execute(args, ctx):
        executed.append(args)

        if scenario == "error":
            return ToolExecutionResult("push failed", ToolStatus.ERROR, exit_code=1)

        if scenario == "mutation":
            (tmp_path / "hook_generated.py").write_text("x = 1")

        return ToolExecutionResult(
            "push result",
            ToolStatus.SUCCESS_EFFECT_UNKNOWN,
            exit_code=1 if scenario == "nonzero_exit" else 0,
            possible_mutation=scenario == "unknown_mutation",
        )

    class Registry(_Registry):
        def get(self, name):
            if name == "git_push":
                return replace(git_push_tool, executor=execute)
            return super().get(name)

    class Client:
        async def chat(self, messages, **kwargs):
            received.append(list(messages))
            if len(received) == 1:
                content = "" if scenario == "no_marker" else "[LOCAL_VERIFIED_REPORT]"
                calls = [ToolCall(id="push", name="git_push", arguments={})]
            else:
                content, calls = "Ответ модели", []

            return ChatResponse(
                message=AssistantMessage(content=content, tool_calls=calls),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    async def approve(call):
        approved.append(call.name)
        return scenario != "denied"

    events = _events()
    events.request_approval = approve
    events.on_assistant_text = texts.append

    task = "Сделай пуш и объясни изменения" if scenario == "compound" else "Сделай пуш"

    result = await AgentLoop(
        client=Client(),
        registry=Registry(),
        session=session,
        events=events,
    ).run(task)

    assert len(received) >= expected_calls
    assert approved == ["git_push"]
    assert len(executed) == (0 if scenario == "denied" else 1)

    if scenario == "success":
        assert len(received) == 1
        assert result.completed
        assert not result.verification_required
        assert "Git push завершился с кодом 0" in result.final_text
        assert texts == [result.final_text]
        assert session.messages[-1]["content"] == result.final_text
    else:
        assert not any("Git push завершился с кодом 0" in text for text in texts)
        if scenario not in {"mutation", "unknown_mutation"}:
            assert len(received) == expected_calls

    if scenario in {"mutation", "unknown_mutation"}:
        assert result.verification_required
        assert not result.completed


@pytest.mark.asyncio
async def test_git_push_snapshot_detects_hook_mutation(tmp_path):
    from dataclasses import replace

    from agent_coder.agent.tool_execution import execute_tool
    from agent_coder.llm.types import ToolCall
    from agent_coder.tools.git import git_push_tool
    from agent_coder.tools.registry import ToolContext

    async def fake_push(args, ctx):
        (tmp_path / "hook_generated.py").write_text("x = 1")
        return ToolExecutionResult(
            "push result",
            ToolStatus.SUCCESS_EFFECT_UNKNOWN,
            exit_code=0,
        )

    tool = replace(git_push_tool, executor=fake_push)
    call = ToolCall(id="push", name="git_push", arguments={})
    result = await execute_tool(call, tool, ToolContext(workspace=str(tmp_path)))

    assert result.changed_paths == ("hook_generated.py",)
    assert not result.possible_mutation


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
