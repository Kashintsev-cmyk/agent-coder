"""Интеграция work_state в AgentLoop: handle в ToolContext, refresh в цикле."""

from __future__ import annotations

import pytest

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage


class _EmptyRegistry:
    def openai_schemas(self, mode):
        return []

    def get(self, name):
        return None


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


def _session() -> Session:
    return Session(id="test-ws", workspace="/tmp", model="m", mode=Mode.ACT)


def _loop(session: Session) -> AgentLoop:
    return AgentLoop(
        session=session,
        client=None,  # type: ignore[arg-type]
        registry=_EmptyRegistry(),  # type: ignore[arg-type]
        events=_events(),
    )


def test_work_state_handle_shares_live_dict() -> None:
    """handle видит изменения, сделанные через session.work_state напрямую."""
    s = _session()
    loop = _loop(s)
    h = loop._work_state_handle()
    s.work_state["findings"] = ["a"]
    assert h.get()["findings"] == ["a"]


def test_refresh_system_prompt_excludes_work_state() -> None:
    """System стабилен: work_state в него не попадает, он в хвосте запроса."""
    s = _session()
    s.work_state = {"findings": ["src/x.py"], "todo": ["fix y"]}
    loop = _loop(s)
    loop._refresh_system_prompt()
    system = s.messages[0]
    assert system["role"] == "system"
    assert "[WORK_STATE]" not in system["content"]
    assert "src/x.py" not in system["content"]
    tail = loop._request_messages()[-1]
    assert tail["role"] == "user"
    assert "[WORK_STATE]" in tail["content"]
    assert "src/x.py" in tail["content"]
    assert "fix y" in tail["content"]


def test_refresh_system_prompt_empty_state_no_block() -> None:
    s = _session()
    loop = _loop(s)
    loop._refresh_system_prompt()
    assert "[WORK_STATE]" not in s.messages[0]["content"]
    assert loop._request_messages() == s.messages


def test_refresh_updates_existing_system_message() -> None:
    """Повторный refresh не дублирует system; волатильное меняется только в хвосте."""
    s = _session()
    loop = _loop(s)
    loop._refresh_system_prompt()
    n_before = len(s.messages)
    system_before = s.messages[0]["content"]
    s.work_state = {"findings": ["a"]}
    loop._refresh_system_prompt()
    assert len(s.messages) == n_before  # не добавилось второе system
    assert s.messages[0]["content"] == system_before  # стабильный префикс цел
    assert "[WORK_STATE]" in loop._request_messages()[-1]["content"]
    assert "[WORK_STATE]" not in s.messages[-1].get("content", "")


def test_request_payload_projects_work_state_for_each_mode() -> None:
    for mode, show_done in (
        (Mode.PLAN, False),
        (Mode.ACT, True),
        (Mode.AUDIT, False),
    ):
        session = Session(
            id=f"test-{mode.value}",
            workspace="/tmp",
            model="m",
            mode=mode,
        )
        session.work_state = {
            "user_requests": ["request"],
            "findings": ["finding"],
            "done": ["completed"],
            "todo": ["next"],
            "open_questions": ["question"],
        }
        session.read_paths = {"src/one.py": "module digest"}
        loop = _loop(session)
        loop._refresh_system_prompt()
        stable_prompt = session.messages[0]["content"]

        payload = loop._request_messages()
        dynamic_tail = payload[-1]["content"]
        assert payload[-1]["role"] == "user"
        assert "[ПРОЧИТАННЫЕ ФАЙЛЫ]" in dynamic_tail
        assert "finding" in dynamic_tail
        assert ("completed" in dynamic_tail) is show_done

        session.work_state["findings"] = ["updated finding"]
        loop._refresh_system_prompt()
        assert session.messages[0]["content"] == stable_prompt
        assert "updated finding" in loop._request_messages()[-1]["content"]


# --- B9.1: reminder + post-audit guard ---------------------------------


class _WsRegistry:
    """read_file + update_work_state для B9.1-тестов."""

    class _ReadTool:
        name = "read_file"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            path = args.get("path", "")
            if path == "missing.py":
                return "Ошибка: файл не найден"
            return f"content of {path}"

    class _WsTool:
        name = "update_work_state"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            return str(ctx.work_state.update(args.get("patch") or {}))

    def openai_schemas(self, mode):
        return []

    def get(self, name):
        if name == "read_file":
            return self._ReadTool()
        if name == "update_work_state":
            return self._WsTool()
        return None

    def is_call_allowed(self, mode, tool, args):
        return True


def _usage() -> Usage:
    return Usage(input_tokens=10, output_tokens=5, cost=0.0)


def _read(path: str) -> ChatResponse:
    return ChatResponse(
        message=AssistantMessage(
            content="",
            tool_calls=[
                ToolCall(id=f"r-{path}", name="read_file", arguments={"path": path})
            ],
        ),
        usage=_usage(),
    )


def _reads(*paths: str) -> ChatResponse:
    return ChatResponse(
        message=AssistantMessage(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"r-{index}-{path}", name="read_file", arguments={"path": path}
                )
                for index, path in enumerate(paths)
            ],
        ),
        usage=_usage(),
    )


def _tool_calls(*calls: tuple[str, dict]) -> ChatResponse:
    return ChatResponse(
        message=AssistantMessage(
            content="",
            tool_calls=[
                ToolCall(id=f"tool-{index}", name=name, arguments=arguments)
                for index, (name, arguments) in enumerate(calls)
            ],
        ),
        usage=_usage(),
    )


def _update(patch: dict) -> ChatResponse:
    return ChatResponse(
        message=AssistantMessage(
            content="",
            tool_calls=[
                ToolCall(
                    id="ws-1", name="update_work_state", arguments={"patch": patch}
                )
            ],
        ),
        usage=_usage(),
    )


def _done(text: str = "готово") -> ChatResponse:
    return ChatResponse(
        message=AssistantMessage(content=text, tool_calls=[]),
        usage=_usage(),
    )


class _ScriptedClient:
    """Клиент по сценарию: список ChatResponse, затем fallback."""

    def __init__(
        self, responses: list[ChatResponse], fallback: ChatResponse | None = None
    ):
        self.responses = responses
        self.fallback = fallback or _done("готово (fallback)")
        self.calls = 0
        self.requests: list[list[dict]] = []

    async def chat(self, messages, **kwargs):
        self.calls += 1
        self.requests.append(list(messages))
        if self.calls <= len(self.responses):
            return self.responses[self.calls - 1]
        return self.fallback


def _audit_session() -> Session:
    s = Session.new(workspace="/tmp", model="m", mode=Mode.AUDIT)
    s.messages = [{"role": "system", "content": "S"}]
    return s


def _act_session() -> Session:
    s = Session.new(workspace="/tmp", model="m", mode=Mode.ACT)
    s.messages = [{"role": "system", "content": "S"}]
    return s
















@pytest.mark.asyncio
async def test_work_state_updates_counter_in_act(monkeypatch) -> None:
    """B9.1: LoopResult.work_state_updates считает итерации с изменением state."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_ACT", 50)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 100)

    responses = [
        _update({"findings+": ["f1"]}),
        _update({"findings+": ["f2"]}),
        _done(),
    ]
    client = _ScriptedClient(responses)

    s = _act_session()
    loop = AgentLoop(client=client, registry=_WsRegistry(), session=s, events=_events())
    res = await loop.run("работа")

    assert res.work_state_updates == 2
    assert res.iterations_used == 3
    assert s.work_state["findings"] == ["f1", "f2"]


# --- B9.1e: PLAN reminder --------------------------------------------


@pytest.mark.asyncio
async def test_plan_does_not_inject_reminder_after_seven_reads(monkeypatch) -> None:
    """PLAN research never gets the periodic AUDIT reminder."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_PLAN", 50)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 100)

    responses = [_read(f"f{i}.py") for i in range(1, 8)] + [_done()]
    client = _ScriptedClient(responses)

    s = Session.new(workspace="/tmp", model="m", mode=Mode.PLAN)
    s.messages = [{"role": "system", "content": "S"}]
    loop = AgentLoop(client=client, registry=_WsRegistry(), session=s, events=_events())
    res = await loop.run("план")

    reminder_msgs = [
        m
        for m in s.messages
        if m.get("role") == "user" and "[НАПОМИНАНИЕ B9.1]" in (m.get("content") or "")
    ]
    assert reminder_msgs == []
    assert res.work_state_updates == 0


@pytest.mark.asyncio
async def test_plan_guard_not_triggered(monkeypatch) -> None:
    """B9.1e: guard в PLAN не срабатывает (только AUDIT)."""
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_PLAN", 50)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 100)

    responses = [
        _read("a.py"),
        _read("b.py"),
        _done(),
    ]
    client = _ScriptedClient(responses, fallback=_update({"todo+": ["bug"]}))

    s = Session.new(workspace="/tmp", model="m", mode=Mode.PLAN)
    s.messages = [{"role": "system", "content": "S"}]
    loop = AgentLoop(client=client, registry=_WsRegistry(), session=s, events=_events())
    res = await loop.run("план")

    # 2 read + 1 done = 3; guard не для PLAN → 4-го вызова нет
    assert client.calls == 3
    assert res.work_state_updates == 0
