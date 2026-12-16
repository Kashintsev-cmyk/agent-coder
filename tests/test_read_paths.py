"""read_paths: прочитанные файлы переживают compress (защита от повторов).

Сессия 6cc7d5bd: 92 read_file, 37 уникальных, 55 повторов после 5 сжатий.
compress() выбрасывает историю чтений → модель не помнит → перечитывает.
read_paths — детерминированный digest (header + def/class/import),
инжектится в system prompt блоком [ПРОЧИТАННЫЕ ФАЙЛЫ].
"""

from __future__ import annotations

import pytest

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.progress import _read_path_keys
from agent_coder.agent.prompts import build_system_prompt, volatile_block
from agent_coder.agent.session import Session
from agent_coder.agent.work_state import make_read_digest, render_read_paths
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage

# ---------- make_read_digest ----------


def test_digest_header_and_defs() -> None:
    result = (
        "x.py (10 строк):\n"
        "    1│ import os\n"
        "    2│ def foo():\n"
        "    3│ class Bar:\n"
        "    4│ from a import b\n"
    )
    d = make_read_digest("x.py", result)
    assert d is not None
    assert "x.py (10 строк)" in d
    assert "import os" in d
    assert "def foo" in d
    assert "class Bar" in d


def test_digest_capped_200() -> None:
    result = "x.py (1):\n" + "\n".join(f"    {i}│ def f{i}():" for i in range(50))
    d = make_read_digest("x.py", result)
    assert d is not None
    assert len(d) <= 200


def test_digest_error_returns_none() -> None:
    for bad in (
        "Ошибка: не указан path",
        "Файл не найден: x.py",
        "Файл слишком большой (999999 байт).",
    ):
        assert make_read_digest("x.py", bad) is None


def test_digest_empty_returns_none() -> None:
    assert make_read_digest("x.py", "") is None
    assert make_read_digest("x.py", "   \n  ") is None


# ---------- render_read_paths ----------


def test_render_empty() -> None:
    assert render_read_paths(None) == ""
    assert render_read_paths({}) == ""


def test_render_block() -> None:
    out = render_read_paths({"a.py": "a.py (5): def foo", "b.py": "b.py (3): x"})
    assert "[ПРОЧИТАННЫЕ ФАЙЛЫ]" in out
    assert "a.py" in out and "b.py" in out
    assert "актуального состояния" in out.lower()


def test_render_hidden_counter() -> None:
    paths = {f"f{i}.py": f"f{i}.py" for i in range(80)}
    out = render_read_paths(paths)
    assert "файлов скрыто" in out


# ---------- build_system_prompt ----------


def test_prompt_includes_read_paths() -> None:
    """read_paths уходят в волатильный хвост, не в system."""
    tail = volatile_block(None, {"x.py": "x.py (5): def foo"})
    assert "[ПРОЧИТАННЫЕ ФАЙЛЫ]" in tail
    assert "x.py" in tail
    assert "[ПРОЧИТАННЫЕ ФАЙЛЫ] — уже читал" not in build_system_prompt("/tmp")


def test_prompt_without_read_paths_no_block() -> None:
    """Без read_paths блока нет (правило в общем системном промпте упоминает
    название — проверяем специфичную строку блока, не подстроку)."""
    assert "[ПРОЧИТАННЫЕ ФАЙЛЫ] — уже читал" not in build_system_prompt("/tmp")
    assert volatile_block(None, None) == ""


# ---------- session roundtrip ----------


def test_read_paths_roundtrip() -> None:
    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.read_paths = {"x.py": "x.py (5): def foo"}
    s2 = Session.from_dict(s.to_dict())
    assert s2.read_paths == {"x.py": "x.py (5): def foo"}


def test_read_paths_from_old_session() -> None:
    """Старые сессии без read_paths грузятся с пустым dict."""
    old = {
        "id": "old",
        "workspace": "/tmp",
        "model": "m",
        "mode": "act",
        "messages": [],
        "total_usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost": 0.0,
        },
    }
    s = Session.from_dict(old)
    assert s.read_paths == {}


# ---------- loop: запись digest + сброс seen_paths при compress ----------


class _Tool:
    name = "read_file"
    read_only = True
    requires_approval = False

    def needs_approval(self, args):
        return False

    async def executor(self, args, ctx):
        path = args.get("path", "x.py")
        return f"{path} (10 строк):\n    1│ import os\n    2│ def foo():"


class _Registry:
    def openai_schemas(self):
        return []

    def get(self, name):
        return _Tool() if name == "read_file" else None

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


class _ReadOnceClient:
    def __init__(self):
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return ChatResponse(
                message=AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})
                    ],
                ),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )
        return ChatResponse(
            message=AssistantMessage(content="готово", tool_calls=[]),
            usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
        )


def test_read_paths_keys_for_read_files() -> None:
    calls = [
        ToolCall(
            id="c1",
            name="read_files",
            arguments={"paths": ["a.py", {"path": "b.py", "offset": 3}]},
        ),
        ToolCall(id="c2", name="read_files", arguments={"paths": "a.py"}),
    ]
    assert _read_path_keys(calls[0]) == ["read_file:a.py", "read_file:b.py"]
    assert _read_path_keys(calls[1]) == []


@pytest.mark.asyncio
async def test_loop_records_read_paths() -> None:
    """После read_file в session.read_paths появляется digest."""
    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    loop = AgentLoop(
        client=_ReadOnceClient(), registry=_Registry(), session=s, events=_events()
    )
    await loop.run("аудит")
    assert "a.py" in s.read_paths
    assert "def foo" in s.read_paths["a.py"]


@pytest.mark.asyncio
async def test_compress_resets_seen_paths(monkeypatch) -> None:
    """Успешная компрессия сбрасывает seen_paths и пересобирает payload."""
    monkeypatch.setattr(loop_mod.config, "MODEL_ROUTER_ENABLED", False)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 3)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.compression._models, "SUMMARY_MODELS", {"m": "m"})
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 100_000)

    compressed = []
    sent = []

    async def fake_compress(session, client, *, tools=None):
        assert client.calls == 1
        compressed.append(client.calls)

        before = len(session.messages)
        session.messages = [
            session.messages[0],
            {"role": "user", "content": "Задача после суммаризации"},
            {"role": "assistant", "content": "SUMMARY_TEST_MARKER"},
            {"role": "user", "content": "Продолжи аудит"},
        ]
        session.prune_tool_result_meta()
        session.reset_context_calibration()
        session.summary_count += 1

        return loop_mod.compression.CompressionResult(
            messages_before=before,
            messages_after=len(session.messages),
            tokens_before=200_000,
            tokens_after=1000,
            summary_count=session.summary_count,
        )

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)

    class _Client:
        def __init__(self):
            self.calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            sent.append([dict(m) for m in messages])

            assert kwargs["context_estimate_tokens"] == (
                loop_mod.compression.estimate_tokens(messages)
            )

            if self.calls == 3:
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
                            arguments={"path": "same.py"},
                        )
                    ],
                ),
                usage=Usage(
                    input_tokens=200_000 if self.calls == 1 else 10,
                    output_tokens=5,
                    cost=0.0,
                ),
            )

    # Принудительно превышаем порог только после первого чтения.
    original_effective = loop_mod.compression.effective_context_tokens

    def effective(session, estimate):
        if session.last_input_tokens == 200_000:
            return 200_000
        return original_effective(session, estimate)

    monkeypatch.setattr(loop_mod.compression, "effective_context_tokens", effective)

    s = Session.new(
        workspace=_LOOP_TEST_WORKSPACE,
        model="m",
        model_manual=True,
    )
    s.messages = [{"role": "system", "content": "S"}]

    client = _Client()
    loop = AgentLoop(
        client=client,
        registry=_Registry(),
        session=s,
        events=_events(),
    )
    await loop.run("аудит")

    assert compressed == [1]
    assert client.calls == 3
    assert s.summary_count == 1
    assert not any(m.get("content") == "SUMMARY_TEST_MARKER" for m in sent[0])
    assert any(m.get("content") == "SUMMARY_TEST_MARKER" for m in sent[1])
    assert not any(m.get("tool_call_id") == "c1" for m in sent[1])
    assert any(m.get("tool_call_id") == "c2" for m in sent[2])


def test_ast_read_digest_keeps_range():
    header = "a.py (строки 2-4 из 6):"
    assert header in (make_read_digest("a.py", header + "\n    2│ @staticmethod") or "")


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
