"""Watchdog «нет прогресса»: loop на чтении останавливается."""

from __future__ import annotations

import pytest

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage
from agent_coder.tools.registry import ToolExecutionResult, ToolStatus


class _ReadFileRegistry:
    """read_file — read_only; всё остальное отсутствует."""

    class _Tool:
        name = "read_file"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return "file content (same every time)"

    def openai_schemas(self):
        return []

    def get(self, name):
        return self._Tool() if name == "read_file" else None

    def is_call_allowed(self, tool, args):
        return True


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


class _AlwaysReadClient:
    """Всегда просит read_file — loop без прогресса."""

    def __init__(self):
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return ChatResponse(
            message=AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(id=f"c{self.calls}", name="read_file", arguments={})
                ],
            ),
            usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
        )


@pytest.mark.asyncio
async def test_no_progress_stops_read_loop(monkeypatch) -> None:
    """read_file без изменения work_state → стоп через N итераций."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 5)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _AlwaysReadClient()
    loop = AgentLoop(
        client=client, registry=_ReadFileRegistry(), session=s, events=_events()
    )
    res = await loop.run("аудит")
    assert res.no_progress
    assert "прогресса" in res.error_message
    # 1-й read_file — новый путь (прогресс, счётчик сброшен), затем 5
    # непрогрессов (тот же путь) → стоп на 6-м вызове.
    # Детектор повторов останавливает цикл раньше общего лимита.
    assert client.calls <= 6


@pytest.mark.asyncio
async def test_work_state_distinct_facts_not_a_loop(monkeypatch) -> None:
    """update_work_state (меняет state) — прогресс, счётчик сбрасывается."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 3)

    class _Tool:
        name = "update_work_state"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            # Уникальный факт на итерацию, но < MAX_ITEMS_PER_FIELD (50),
            # иначе normalize отбросит новые и state замрёт (это отдельный
            # корректный сценарий — см. test_no_progress_stops_read_loop).
            n = len(ctx.work_state.get()["findings"])
            ctx.work_state.update({"findings+": [f"f{n}"]})
            return "ok"

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "update_work_state" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            # 5 итераций с прогрессом (update_work_state), потом — финал.
            if self.calls > 5:
                return ChatResponse(
                    message=AssistantMessage(content="готово", tool_calls=[]),
                    usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
                )
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{self.calls}",
                            name="update_work_state",
                            arguments={"patch": {"findings+": [f"x{self.calls}"]}},
                        )
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    res = await loop.run("задача")
    # Прогресс был (work_state менялся) → no_progress False, задача завершена.
    assert not res.no_progress
    assert not res.limit_reached
    assert res.iterations_used == 6  # 5 с tool_call + 1 финальный текст


@pytest.mark.asyncio
async def test_unique_paths_are_progress_in_plan(monkeypatch) -> None:
    """AUDIT: 12 разных read_file — прогресс, watchdog НЕ срабатывает.

    Регресс сессии a1b0a44b: 12 уникальных файлов, work_state пуст
    (модель не звала update_work_state) → watchdog ложно останавливал
    легитимный аудит. Новый путь = прогресс охвата.
    """
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 5)

    class _Tool:
        name = "read_file"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return _structured_read(args)

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "read_file" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        """12 итераций: каждый раз новый файл, затем финал."""

        def __init__(self):
            self.calls = 0
            self.paths = [f"file{i}.py" for i in range(12)]

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls > 12:
                return ChatResponse(
                    message=AssistantMessage(content="готово", tool_calls=[]),
                    usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
                )
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{self.calls}",
                            name="read_file",
                            arguments={"path": self.paths[self.calls - 1]},
                        )
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    res = await loop.run("изучи модуль")
    assert not res.no_progress, "12 уникальных файлов — легитимный аудит"
    # 12 чтений + финальный ответ; audit guard удалён.
    assert client.calls == 13
    assert res.work_state_updates == 0, "findings так и не записаны"
    assert res.iterations_used == 13, "break на 13-й итерации + guard, без роста"


@pytest.mark.asyncio
async def test_list_files_path_is_progress(monkeypatch, tmp_path) -> None:
    """list_files читает args['path'] (не 'sub') — прогресс по папкам.

    Регресс 75f25748: 3x list_files sub=None в session, ключ всегда
    list_files:. → watchdog ложно срабатывал. Tool читает args['path'].
    """
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 5)

    class _Tool:
        name = "list_files"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return f"files in {args.get('path')}"

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "list_files" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        def __init__(self):
            self.calls = 0
            self.paths = [
                "tests",
                "agent_coder",
                "docs",
                "benchmark",
                "deploy",
                "scripts",
            ]

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls > len(self.paths):
                return ChatResponse(
                    message=AssistantMessage(content="готово", tool_calls=[]),
                    usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
                )
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{self.calls}",
                            name="list_files",
                            arguments={"path": self.paths[self.calls - 1]},
                        )
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=str(tmp_path), model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    res = await loop.run("аудит")
    assert not res.no_progress, "6 разных папок — прогресс, не loop"
    assert client.calls == 7


class _WriteRegistry:
    """write_file — мутирующий, требует approval."""

    class _Tool:
        name = "write_file"
        read_only = False
        requires_approval = True

        def needs_approval(self, args):
            return True

        async def executor(self, args, ctx):
            return "ok"  # недостижимо при reject

    def openai_schemas(self):
        return []

    def get(self, name):
        return self._Tool() if name == "write_file" else None

    def is_call_allowed(self, tool, args):
        return True


class _AlwaysWriteClient:
    """Всегда просит write_file — loop без прогресса при reject."""

    def __init__(self):
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return ChatResponse(
            message=AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"c{self.calls}",
                        name="write_file",
                        arguments={"path": "x.py", "content": "y"},
                    )
                ],
            ),
            usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
        )


@pytest.mark.asyncio
async def test_user_rejection_not_progress(monkeypatch) -> None:
    """B9.2g.7: 'Отклонено пользователем' не считается прогрессом."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 3)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)

    async def _reject(tc):
        return False  # пользователь всегда отклоняет

    events = LoopEvents(
        on_assistant_text=lambda *a: None,
        on_tool_call=lambda *a: None,
        on_tool_result=lambda *a: None,
        on_usage=lambda *a: None,
        on_error=lambda *a: None,
        request_approval=_reject,
    )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _AlwaysWriteClient()
    loop = AgentLoop(client=client, registry=_WriteRegistry(), session=s, events=events)
    res = await loop.run("правка")

    assert res.no_progress, "reject write не должен считаться прогрессом"
    assert "прогресса" in res.error_message
    # reject не прогресс → счётчик растёт с 1-й итерации → стоп на 3-й
    assert client.calls == 3
    # tool-сообщения содержат reject-текст (sanity)
    tool_msgs = [m for m in s.messages if m.get("role") == "tool"]
    assert any("Отклонено пользователем" in (m.get("content") or "") for m in tool_msgs)


@pytest.mark.asyncio
async def test_run_command_read_only_is_not_progress(monkeypatch, tmp_path) -> None:
    """Успешные run_command с ls не сбрасывают watchdog прогресса."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 3)
    monkeypatch.setattr(loop_mod.config, "MAX_IDENTICAL_CALLS", 10)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)

    class _Tool:
        read_only = False
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return "file listing"

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "run_command" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{self.calls}",
                            name="run_command",
                            arguments={"command": "ls"},
                        )
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=str(tmp_path), model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    res = await loop.run("посмотри файлы")

    assert res.no_progress
    assert client.calls == 3


@pytest.mark.asyncio
async def test_identical_calls_with_different_results_not_stopped(monkeypatch) -> None:
    """Одинаковые git_status с разными результатами не считаются повтором."""
    monkeypatch.setattr(
        loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", config.MAX_IDENTICAL_CALLS + 2
    )
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)

    class _Tool:
        read_only = True
        requires_approval = False

        def __init__(self):
            self.calls = 0

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            self.calls += 1
            return f"status {self.calls}"

    class _Registry:
        def __init__(self):
            self.tool = _Tool()

        def openai_schemas(self):
            return []

        def get(self, name):
            return self.tool if name == "git_status" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            tool_calls = (
                [ToolCall(id=f"c{self.calls}", name="git_status", arguments={})]
                if self.calls <= config.MAX_IDENTICAL_CALLS
                else []
            )
            return ChatResponse(
                message=AssistantMessage(
                    content="готово" if not tool_calls else "", tool_calls=tool_calls
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    res = await loop.run("проверь статус")

    assert not res.no_progress
    assert client.calls == config.MAX_IDENTICAL_CALLS + 1


@pytest.mark.asyncio
async def test_distinct_files_continue_despite_legacy_read_limit(monkeypatch) -> None:
    """Productive reads must not trigger the legacy read-only limit."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 1)
    monkeypatch.setattr(loop_mod.config, "MAX_IDENTICAL_CALLS", 3)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    paths = [f"src/file{i}.py" for i in range(5)]

    class _Tool:
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return _structured_read(args)

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "read_file" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            tool_calls = (
                [
                    ToolCall(
                        id=f"c{self.calls}",
                        name="read_file",
                        arguments={"path": paths[self.calls - 1]},
                    )
                ]
                if self.calls <= len(paths)
                else []
            )
            return ChatResponse(
                message=AssistantMessage(
                    content="готово" if not tool_calls else "", tool_calls=tool_calls
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    session = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    session.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    agent_loop = AgentLoop(
        client=client, registry=_Registry(), session=session, events=_events()
    )

    result = await agent_loop.run("посмотри исходники")

    assert not result.no_progress
    assert client.calls == 6
    assert result.completed


@pytest.mark.asyncio
async def test_identical_calls_stopped_by_detector() -> None:
    """Одинаковые tool_calls подряд — детектор повторов останавливает цикл."""

    class _Tool:
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return "ok"

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "update_work_state" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{self.calls}",
                            name="update_work_state",
                            arguments={"patch": {"findings+": ["same"]}},
                        )
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    res = await loop.run("задача")
    assert res.no_progress
    assert "Нет прогресса" in res.error_message
    assert "update_work_state" in res.error_message
    assert "без изменений" in res.error_message
    assert "Следующий шаг" in res.error_message
    assert client.calls == config.MAX_IDENTICAL_CALLS


@pytest.mark.asyncio
async def test_different_failed_shell_commands_trigger_watchdog(monkeypatch) -> None:
    """Разные shell-команды с ненулевым exit code считаются ошибками."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 10)
    monkeypatch.setattr(loop_mod.config, "MAX_IDENTICAL_CALLS", 10)
    monkeypatch.setattr(loop_mod.config, "MAX_CONSECUTIVE_ERRORS", 3)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)

    commands = ["false", "python missing.py", "pytest missing_test.py"]

    class _Tool:
        read_only = False
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return ToolExecutionResult(
                f"exit code: 1 — {args['command']}",
                ToolStatus.ERROR,
                exit_code=1,
            )

    class _Registry:
        def openai_schemas(self):
            return []

        def get(self, name):
            return _Tool() if name == "run_command" else None

        def is_call_allowed(self, tool, args):
            return True

    class _Client:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            command = commands[self.calls - 1]
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"c{self.calls}",
                            name="run_command",
                            arguments={"command": command},
                        )
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    session = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    session.messages = [{"role": "system", "content": "S"}]
    client = _Client()
    agent_loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=session,
        events=_events(),
    )

    result = await agent_loop.run("исправь ошибку")

    assert result.watchdog_triggered
    assert result.consecutive_errors == 3
    assert client.calls == 3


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


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
