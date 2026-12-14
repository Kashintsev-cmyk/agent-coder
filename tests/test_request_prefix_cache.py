"""Интеграция: стабильный префикс запроса + волатильный хвост в AgentLoop.

Проверяем главное свойство фикса: между итерациями messages[0] (system)
не меняется, даже если work_state обновился и появились новые read_paths.
Волатильный блок подмешивается только в запрос, в истории сессии его нет.
"""

from __future__ import annotations

from typing import Any

from agent_coder.agent.compression import estimate_tokens
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage


class _ReadRegistry:
    """Registry с одним read_file, который возвращает предсказуемый текст."""

    class _Tool:
        name = "read_file"
        read_only = True
        requires_approval = False

        def needs_approval(self, args):
            return False

        async def executor(self, args, ctx):
            path = args.get("path", "x.py")
            return f"{path} (10 строк):\n    1│ import os\n    2│ def foo():"

    def openai_schemas(self):
        return []

    def get(self, name):
        return self._Tool() if name == "read_file" else None

    def is_call_allowed(self, tool, args):
        return True


class _RecordingClient:
    """Запоминает messages КАЖДОГО запроса — как их увидел провайдер."""

    def __init__(self) -> None:
        self.sent: list[list[dict[str, Any]]] = []
        self._calls = 0

    async def chat(self, messages: list[dict[str, Any]], **kwargs) -> ChatResponse:
        # Снимок: loop может менять свой список после вызова.
        self.sent.append([dict(m) for m in messages])
        self._calls += 1
        if self._calls == 1:
            msg = AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})
                ],
            )
        else:
            msg = AssistantMessage(content="готово", tool_calls=[])
        return ChatResponse(
            message=msg,
            usage=Usage(input_tokens=100, output_tokens=10, cost=0.01),
            raw=None,
        )


def _events(on_tool_result=None) -> LoopEvents:
    async def request_approval(tc):
        return True

    return LoopEvents(
        on_assistant_text=lambda *a: None,
        on_tool_call=lambda *a: None,
        on_tool_result=on_tool_result or (lambda *a: None),
        on_usage=lambda *a: None,
        on_error=lambda *a: None,
        request_approval=request_approval,
    )


def _session(tmp_path) -> Session:
    return Session(
        id="test-prefix",
        workspace=str(tmp_path),
        model="openai/gpt-6-luna",
        mode=Mode.ACT,
    )


def _loop(session: Session, client, registry=None, events=None) -> AgentLoop:
    return AgentLoop(
        session=session,
        client=client,  # type: ignore[arg-type]
        registry=(registry or _ReadRegistry()),  # type: ignore[arg-type]
        events=events or _events(),
        yolo=True,
    )


async def test_system_message_identical_between_iterations(tmp_path) -> None:
    """messages[0] не меняется, хотя work_state и read_paths изменились."""
    client = _RecordingClient()
    session = _session(tmp_path)
    loop = _loop(session, client)

    await loop.run("прочитай a.py")

    assert len(client.sent) >= 2, "нужно минимум две итерации"
    first_system = client.sent[0][0]
    assert first_system["role"] == "system"
    for i, sent in enumerate(client.sent[1:], start=1):
        assert sent[0] == first_system, (
            f"итерация {i}: system prompt изменился — prefix-кэш промахнётся"
        )
    # read_paths действительно пополнились — иначе тест ничего не проверяет.
    assert "a.py" in session.read_paths


async def test_context_snapshot_is_persisted_and_requests_grow_by_append(
    tmp_path,
) -> None:
    """Снимок контекста сохраняется один раз; следующий запрос продолжает префикс."""
    client = _RecordingClient()
    session = _session(tmp_path)
    session.work_state = {
        "user_requests": ["исходный запрос"],
        "findings": ["факт из цикла"],
        "done": ["готовый пункт"],
        "todo": ["следующий шаг"],
        "open_questions": ["открытый вопрос"],
    }
    session.read_paths = {"src/one.py": "module digest"}
    loop = _loop(session, client)

    await loop.run("прочитай a.py")

    snapshot = client.sent[0][1]
    assert snapshot["role"] == "user"
    content = snapshot["content"]
    assert isinstance(content, str)
    assert "[WORK_STATE]" in content
    assert "факт из цикла" in content
    assert "исходный запрос" in content
    assert "готовый пункт" in content
    assert "следующий шаг" in content
    assert "открытый вопрос" in content
    assert "[ПРОЧИТАННЫЕ ФАЙЛЫ]" in content
    assert "src/one.py" in content
    assert "module digest" in content
    assert client.sent[1][: len(client.sent[0])] == client.sent[0]
    assert session.messages[1] == snapshot


async def test_forked_session_loads_context_on_first_turn(tmp_path) -> None:
    source = Session.new(str(tmp_path), "openai/gpt-6-luna", Mode.PLAN)
    source.work_state = {"todo": ["закончить рефакторинг"]}
    source.add_message({"role": "assistant", "content": "не переносить старый ответ"})
    source.save()
    child = Session.fork(source.id)
    assert child is not None
    client = _RecordingClient()
    await _loop(child, client).run("Продолжи")
    assert "закончить рефакторинг" in client.sent[0][1]["content"]
    assert all(
        "не переносить старый ответ" not in str(message.get("content"))
        for message in client.sent[0]
    )


async def test_context_snapshot_is_not_rebuilt_each_iteration(tmp_path) -> None:
    """В истории остаётся один исходный снимок, без дублирования на каждом запросе."""
    client = _RecordingClient()
    session = _session(tmp_path)
    session.work_state = {"findings": ["факт"]}
    loop = _loop(session, client)

    await loop.run("прочитай a.py")

    snapshots = [
        msg
        for msg in session.messages
        if msg.get("role") == "user"
        and "[КОНТЕКСТ СЕССИИ — начало хода]" in str(msg.get("content", ""))
    ]
    assert len(snapshots) == 1
    assert "[WORK_STATE]" in snapshots[0]["content"]


async def test_history_is_prefix_of_request(tmp_path) -> None:
    """Длинное чтение видно целиком, затем сокращается в проекции."""

    class _LongReadRegistry(_ReadRegistry):
        class _Tool(_ReadRegistry._Tool):
            async def executor(self, args, ctx):
                content = await super().executor(args, ctx)
                return content + "\n" + "    3│ value = 123\n" * 100

    client = _RecordingClient()
    session = _session(tmp_path)
    loop = _loop(session, client, registry=_LongReadRegistry())

    await loop.run("прочитай a.py")

    assert len(client.sent) >= 2
    tool_messages_in_second_request = [
        m for m in client.sent[1] if m.get("role") == "tool"
    ]
    assert len(tool_messages_in_second_request) == 1
    assert "def foo" in tool_messages_in_second_request[0]["content"]
    assert session.last_estimate_tokens == estimate_tokens(client.sent[-1])

    # Полная история остаётся нетронутой для компрессии и экспорта.
    stored_tool_messages = [m for m in session.messages if m.get("role") == "tool"]
    assert len(stored_tool_messages) == 1
    assert "def foo" in stored_tool_messages[0]["content"]

    # Вариант A: внутри того же хода результат остаётся полным, префикс стабилен.
    projected, _ = loop._request_payload()
    projected_tool_messages = [m for m in projected if m.get("role") == "tool"]
    assert len(projected_tool_messages) == 1
    assert "def foo" in projected_tool_messages[0]["content"]

    # Уплотнение меняет только хвост после чтения; новая проекция стабильна
    # между запросами, пока история и состояние сессии не меняются.
    full_request = client.sent[-1]
    tool_index = next(
        i for i, message in enumerate(full_request) if message.get("role") == "tool"
    )
    assert full_request[:tool_index] == projected[:tool_index]
    projected_again, _ = loop._request_payload()
    assert projected_again == projected

    # Новый ход (новый user) — прошлое чтение сжимается и маркером остаётся.
    session.add_message({"role": "user", "content": "дальше"})
    next_turn, _ = loop._request_payload()
    next_tool_messages = [m for m in next_turn if m.get("role") == "tool"]
    assert len(next_tool_messages) == 1
    assert "def foo" not in next_tool_messages[0]["content"]
    assert "a.py" in next_tool_messages[0]["content"]


def test_compaction_never_rewrites_already_sent_prefix() -> None:
    """Компакция чтений не трогает сообщения текущего turn'а (сессия a3067c91).

    Дефект: `_compact_consumed_read_results` считала результат «использованным»,
    как только после tool появлялся assistant. Тот же индекс истории отправлялся
    провайдеру сначала полным текстом, затем маркером — префикс менялся задним
    числом, и prefix-кеш инвалидировался на всём хвосте (замер: 37 из 58
    запросов читали из кеша только system prompt).

    Граница сжатия — начало текущего turn'а: результат последнего tool-вызова
    ещё не завершён, он обязан уйти полным.
    """
    from agent_coder.agent.loop import (
        _compact_consumed_read_results,
        _compactable_before,
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "задача"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "a.py\n1│ def foo():"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2"}]},
    ]

    # Начало текущего turn'а — task-user (индекс 1), всё после него неприкосновенно.
    boundary = _compactable_before(messages)
    assert boundary == 1

    history = [dict(m) for m in messages]
    _compact_consumed_read_results(history, stable_upto=boundary)

    # Хвост текущего turn'а (индексы >= boundary) не изменён.
    assert history[boundary:] == messages[boundary:]


def test_compaction_applies_once_turn_is_sent() -> None:
    """После завершения turn'а старое чтение сжимается — и не пересматривается."""
    from agent_coder.agent.loop import (
        _compact_consumed_read_results,
        _compactable_before,
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "задача"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "a.py\n1│ def foo():" + "\nvalue = 123" * 100,
        },
        {"role": "assistant", "content": "готово", "tool_calls": []},
        {"role": "user", "content": "дальше"},
    ]

    # Новый user начал следующий turn: чтение c1 стало прошлым ходом и его
    # можно сжать, не меняя ничего внутри текущего.
    boundary = _compactable_before(messages)
    assert boundary == 5

    history = [dict(m) for m in messages]
    assert _compact_consumed_read_results(history, stable_upto=boundary) == 1
    assert "def foo" not in history[3]["content"]
    assert "a.py" in history[3]["content"]

    # Повторная проекция того же префикса даёт тот же результат — идемпотентно.
    again = [dict(m) for m in messages]
    _compact_consumed_read_results(again, stable_upto=boundary)
    assert again[:boundary] == history[:boundary]


def test_projection_is_prefix_within_turn() -> None:
    """Проекция запроса N — префикс проекции запроса N+1 внутри одного хода.

    Инвариант prefix-кеша: модель читает файлы, каждый tool-результат
    уходит в запрос полным, и ни один уже отправленный байт не меняется.
    Старая граница (последний assistant) этот инвариант нарушала.
    """
    from agent_coder.agent.loop import (
        _compact_consumed_read_results,
        _compactable_before,
    )

    def project(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        history = [dict(m) for m in msgs]
        _compact_consumed_read_results(history, stable_upto=_compactable_before(msgs))
        return history

    base: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "задача"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "a.py\n1│ def foo():"},
    ]
    first = project(base)

    grown = base + [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "b.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c2", "content": "b.py\n1│ x = 1"},
    ]
    second = project(grown)

    assert second[: len(first)] == first


async def test_no_rebuild_when_state_unchanged(tmp_path) -> None:
    """Сборка system prompt кэшируется: без изменений — тот же объект строки."""
    client = _RecordingClient()
    session = _session(tmp_path)
    loop = _loop(session, client)

    loop._refresh_system_prompt()
    first = session.messages[0]["content"]
    loop._refresh_system_prompt()
    second = session.messages[0]["content"]
    assert first == second


async def test_tool_result_metadata_roundtrip(tmp_path) -> None:
    from agent_coder.agent.history_search import message_id

    client = _RecordingClient()
    session = _session(tmp_path)
    loop = _loop(session, client)

    await loop.run("прочитай a.py")

    results = [message for message in session.messages if message.get("role") == "tool"]
    assert len(results) == 1

    message = results[0]
    identifier = message_id(message)

    expected = {
        "status": "success_no_change",
        "exit_code": None,
        "changed": False,
        "possible_mutation": False,
    }

    assert session.tool_result_meta == {identifier: expected}

    # Метаданные не попадают в сообщения провайдера.
    assert set(message) == {"role", "tool_call_id", "content"}
    for request in client.sent:
        for item in request:
            assert "tool_result_meta" not in item

    session.save()
    restored = Session.load(session.id)

    assert restored is not None
    assert restored.messages == session.messages
    assert restored.tool_result_meta == session.tool_result_meta

    # Старый формат JSON без нового поля остаётся совместимым.
    legacy = session.to_dict()
    legacy.pop("tool_result_meta")
    assert Session.from_dict(legacy).tool_result_meta == {}

    # Некорректное поле не мешает загрузке.
    legacy["tool_result_meta"] = None
    assert Session.from_dict(legacy).tool_result_meta == {}

    # Дочерняя сессия не наследует метаданные старой истории.
    child = Session.fork(session.id)
    # Используем валидный ID для проверки fork.
    if child is None:
        session.id = "abcdef12"
        session.save()
        child = Session.fork(session.id)

    assert child is not None
    assert child.tool_result_meta == {}
    assert child.messages == []

    # Удаление сообщения очищает только его метаданные.
    restored.tool_result_meta["orphan"] = expected.copy()
    restored.prune_tool_result_meta()

    assert restored.tool_result_meta == {identifier: expected}

    restored.messages = []
    restored.prune_tool_result_meta()

    assert restored.tool_result_meta == {}
