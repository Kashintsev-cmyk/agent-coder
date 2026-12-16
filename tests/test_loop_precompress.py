"""Pre-check компрессии по фактически отправляемой проекции.

Оценка текущего запроса калибруется по предыдущей паре
usage.input_tokens / estimate_tokens отправленной истории.

Исходная история может быть существенно больше проекции.
Предыдущий input не является нижней границей нового запроса,
если доступна измеренная пара для калибровки.
"""

from __future__ import annotations

import pytest

from agent_coder.agent import loop as loop_mod
from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.session import Session
from agent_coder.llm.types import AssistantMessage, ChatResponse, ToolCall, Usage


class _Tool:
    name = "read_file"
    read_only = True
    requires_approval = False

    def needs_approval(self, args):
        return False

    async def executor(self, args, ctx):
        # Крупный результат: имитирует tool, добавляющий много токенов.
        return f"{args.get('path', 'x.py')} (500 строк):\n" + ("x" * 8000)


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


class _Client:
    """Первый запрос: read_file (крупный). Второй: финал."""

    def __init__(self):
        self.calls = 0
        self.input_tokens_seen: list[int] = []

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


@pytest.mark.asyncio
async def test_precompress_triggers_on_delta(monkeypatch) -> None:
    """last_input_tokens ниже soft, но delta новых сообщений выводит за порог.

    Сценарий: soft маленький (100). Первый запрос: last=10 (ниже). После
    read_file добавлен крупный tool-результат (~2000 токенов). Перед вторым
    запросом pre-check должен увидеть effective = 10 + ~2000 > 100 и вызвать
    compress.
    """
    # Уменьшаем soft, чтобы delta сработала.
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 100)

    compressed = {"count": 0}

    async def fake_compress(session, client, *, tools=None):
        compressed["count"] += 1

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    s.last_input_tokens = 10  # ниже soft=100
    client = _Client()
    loop = AgentLoop(client=client, registry=_Registry(), session=s, events=_events())
    await loop.run("задача")

    # compress должен был вызваться на 2-й итерации (delta > soft)
    assert compressed["count"] >= 1, (
        "pre-check не сработал: delta новых сообщений не учтён"
    )


@pytest.mark.asyncio
async def test_precompress_not_triggered_without_delta(monkeypatch) -> None:
    """last_input_tokens ниже soft, новых сообщений нет — compress не нужен."""
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 100_000)

    compressed = {"count": 0}

    async def fake_compress(session, client, *, tools=None):
        compressed["count"] += 1

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    class _FinalClient:
        async def chat(self, messages, **kwargs):
            return ChatResponse(
                message=AssistantMessage(content="готово", tool_calls=[]),
                usage=Usage(input_tokens=10, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    s.last_input_tokens = 10
    loop = AgentLoop(
        client=_FinalClient(), registry=_Registry(), session=s, events=_events()
    )
    await loop.run("задача")

    assert compressed["count"] == 0


# --- единицы: дельта в шкале провайдера, а не в шкале эвристики ---
#
# last_input_tokens — факт провайдера (usage.input_tokens), delta_tokens —
# эвристика estimate_tokens (кириллица/2 + латиница/4). Складывать их
# напрямую нельзя: на 115 живых сессиях отношение провайдер/эвристика
# разошлось в 0.31..1.85 раза. Дельту переводим коэффициентом, снятым с
# прошлого запроса (last_input_tokens / last_estimate_tokens).


@pytest.mark.asyncio
async def test_delta_scaled_by_measured_ratio(monkeypatch) -> None:
    """Эвристика занижает вдвое → дельта удваивается, сжатие успевает.

    last=100 (факт), эвристика той же истории = 50 → ratio = 2.0.
    На первой итерации delta_estimate ≈ 2480 (промт режима + история), в
    шкале провайдера это ≈ 4960, то есть effective ≈ 5060. Порог 3000: с
    калибровкой сжатие срабатывает, без неё (100 + 2480 = 2580) — нет.
    """
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 3000)
    compressed = {"count": 0}

    async def fake_compress(session, client, *, tools=None):
        compressed["count"] += 1

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    s.last_input_tokens = 100
    s.last_estimate_tokens = 50  # ratio = 2.0
    await AgentLoop(
        client=_Client(), registry=_Registry(), session=s, events=_events()
    ).run("задача")

    assert compressed["count"] >= 1


@pytest.mark.asyncio
async def test_delta_clamped_by_ceiling(monkeypatch) -> None:
    """Вырожденный ratio (>RATIO_CEIL) не раздувает дельту бесконечно.

    last=100 и эвристика 1 дают «сырой» ratio 100. На первой итерации
    delta_estimate ≈ 2480 (промт режима + история). С клэмпом до 2.0
    дельта ≈ 4960, effective ≈ 5060 — при soft=100_000 сжатия нет.
    Без клэмпа дельта была бы ≈ 248000 и сжатие сработало бы.
    """
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 100_000)
    compressed = {"count": 0}

    async def fake_compress(session, client, *, tools=None):
        compressed["count"] += 1

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    s.last_input_tokens = 100
    s.last_estimate_tokens = 1  # ratio был бы 100
    await AgentLoop(
        client=_Client(), registry=_Registry(), session=s, events=_events()
    ).run("задача")

    assert compressed["count"] == 0


def test_ratio_bounds_are_asymmetric_by_design() -> None:
    """Верхняя граница покрывает наблюдённый максимум, нижняя — намеренно уже.

    CEIL=2.0 >= 1.85 (максимум по 115 живым сессиям) — занижение эвристики
    компенсируется полностью. FLOOR=0.5 отсекает крайние 0.31: там
    расхождение вызвано содержимым, которого эвристика не видит вовсе
    (картинки, бинарные результаты), и опускать коэффициент ниже значило бы
    занижать порог и рисковать ответом 400 context-length.
    """
    assert loop_mod.compression.RATIO_CEIL >= 1.85
    assert 0 < loop_mod.compression.RATIO_FLOOR < 1 < loop_mod.compression.RATIO_CEIL


@pytest.mark.asyncio
async def test_no_ratio_without_previous_fact(monkeypatch) -> None:
    """Новая сессия: факта провайдера нет → коэффициент 1.0, старое поведение."""
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 100)
    compressed = {"count": 0}

    async def fake_compress(session, client, *, tools=None):
        compressed["count"] += 1

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    s.last_input_tokens = 10
    s.last_estimate_tokens = 0  # нет факта
    await AgentLoop(
        client=_Client(), registry=_Registry(), session=s, events=_events()
    ).run("задача")

    # delta по эвристике (~2000) > soft=100 без всякой калибровки.
    assert compressed["count"] >= 1


@pytest.mark.asyncio
async def test_estimate_tokens_recorded_after_request(monkeypatch) -> None:
    """После запроса сохраняется эвристика ровно той истории, что ушла."""
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 10**9)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    class _Final:
        async def chat(self, messages, **kwargs):
            return ChatResponse(
                message=AssistantMessage(content="готово", tool_calls=[]),
                usage=Usage(input_tokens=4242, output_tokens=5, cost=0.0),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "system", "content": "S"}]
    await AgentLoop(
        client=_Final(), registry=_Registry(), session=s, events=_events()
    ).run("задача")

    assert s.last_input_tokens == 4242
    # Эвристика не нулевая и не равна факту случайно: она посчитана по
    # реальной истории (короткая, поэтому меньше usage провайдера).
    assert s.last_estimate_tokens > 0


@pytest.mark.asyncio
async def test_resume_does_not_double_count_history(monkeypatch) -> None:
    """Возобновлённая сессия не сжимается на старте по двойному счёту.

    Баг: last_llm_messages_len=0 в начале run(), поэтому new_msgs — ВСЯ
    история. Дельта = estimate(вся история) × ratio прибавлялась к
    last_input_tokens, который эту же историю уже измерил → effective
    удваивался и compress срабатывал на первой итерации, хотя реальный
    контекст вдвое ниже порога.

    Сценарий: история на 40000 эвристических токенов, факт провайдера
    80000 (занижение 2x), порог 100000. Без фикса effective ≈ 160000.
    """
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 100_000)
    compressed = {"count": 0}

    async def fake_compress(session, client, *, tools=None):
        compressed["count"] += 1

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    class _FinalClient:
        async def chat(self, messages, **kwargs):
            return ChatResponse(
                message=AssistantMessage(content="готово", tool_calls=[]),
                usage=Usage(input_tokens=80_000, output_tokens=5, cost=0.0),
            )

    # 160000 символов латиницы → 40000 эвристических токенов.
    big = "x" * 80_000
    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": big},
        {"role": "assistant", "content": big},
    ]
    # Факт провайдера по этой же истории: занижение ровно вдвое.
    s.last_input_tokens = 80_000
    s.last_estimate_tokens = 40_000

    await AgentLoop(
        client=_FinalClient(), registry=_Registry(), session=s, events=_events()
    ).run("задача")

    assert compressed["count"] == 0, (
        "compress сработал на старте: last_input_tokens уже покрывает историю, "
        "прибавлять к нему её же эвристику нельзя"
    )


def test_provider_ratio_calibration_bounds() -> None:
    from types import SimpleNamespace

    for actual, estimate, expected in (
        (0, 10000, 1.0),
        (10000, 0, 1.0),
        (0, 0, 1.0),
        (3100, 10000, 0.5),
        (5000, 10000, 0.5),
        (10000, 10000, 1.0),
        (18500, 10000, 1.85),
        (20000, 10000, 2.0),
        (35000, 10000, 2.0),
    ):
        session = SimpleNamespace(
            last_input_tokens=actual,
            last_estimate_tokens=estimate,
        )
        assert loop_mod.compression.provider_ratio(session) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_input", "previous_estimate", "soft", "expected"),
    [
        (40_000, 40_000, 60_000, 0),
        (100_000, 100_000, 60_000, 0),
        (40_000, 40_000, 1_000, 1),
        (100_000, 0, 60_000, 1),
    ],
    ids=[
        "raw-history-over-limit",
        "previous-input-over-limit",
        "projection-over-limit",
        "legacy-without-calibration",
    ],
)
async def test_precompress_uses_actual_projection(
    monkeypatch,
    previous_input,
    previous_estimate,
    soft,
    expected,
) -> None:
    from copy import deepcopy

    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: soft)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_TASK", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_COST_PER_SESSION", 10_000.0)
    monkeypatch.setattr(loop_mod.config, "MAX_ITERATIONS_NO_PROGRESS", 50)

    events = []
    sent = []

    async def fake_compress(session, client, *, tools=None):
        events.append("compress")
        return None

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)

    class _FinalClient:
        async def chat(self, messages, **kwargs):
            events.append("chat")
            sent.append((deepcopy(messages), dict(kwargs)))
            return ChatResponse(
                message=AssistantMessage(content="готово", tool_calls=[]),
                usage=Usage(
                    input_tokens=4000,
                    output_tokens=5,
                    cost=0.0,
                ),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m", model_manual=True)

    original_result = (
        "[untrusted]\n"
        + "a.py (строки 1-10000 из 10000):\n"
        + "x" * 480_000
        + "\n[/untrusted]"
    )

    s.messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "Прочитай файл"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "historical-read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"a.py"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "historical-read",
            "content": original_result,
        },
        {
            "role": "assistant",
            "content": "Файл прочитан.",
        },
    ]

    s.last_input_tokens = previous_input
    s.last_estimate_tokens = previous_estimate

    assert loop_mod.compression.estimate_tokens(s.messages) > 100_000

    await AgentLoop(
        client=_FinalClient(),
        registry=_Registry(),
        session=s,
        events=_events(),
    ).run("Новая независимая задача")

    # Проверяем не только число вызовов, но и их порядок.
    if expected:
        assert events == ["compress"]
        assert not sent
        assert s.messages[3]["content"] == original_result
        assert s.last_input_tokens == previous_input
        assert s.last_estimate_tokens == previous_estimate
        return

    assert events == ["chat"]
    assert len(sent) == 1

    messages, kwargs = sent[0]

    historical = [m for m in messages if m.get("tool_call_id") == "historical-read"]
    assert len(historical) == 1
    assert historical[0]["content"].startswith("[Результат чтения ")

    # Оригинальная история не изменена.
    assert s.messages[3]["content"] == original_result

    # Оценка соответствует реально отправленному payload.
    estimate = loop_mod.compression.estimate_tokens(messages)

    assert estimate < 60_000
    assert kwargs["context_estimate_tokens"] == estimate
    assert s.last_estimate_tokens == estimate
    assert s.last_input_tokens == 4000

    assert kwargs["compacted_reads"] == 1
    assert kwargs["compacted_results"] == 1

    assert kwargs["compacted_chars_saved"] == (
        len(original_result) - len(historical[0]["content"])
    )

    if previous_estimate > 0:
        assert (estimate > soft) == bool(expected)


@pytest.mark.parametrize(
    ("target_model", "user_selected", "expected"),
    [
        ("m", True, (80_000, 40_000)),
        ("m", False, (80_000, 40_000)),
        ("other", True, (0, 0)),
        ("other", False, (0, 0)),
    ],
)
def test_context_calibration_model_change(
    target_model, user_selected, expected
) -> None:
    s = Session.new(
        workspace=_LOOP_TEST_WORKSPACE,
        model="m",
    )
    s.last_input_tokens = 80_000
    s.last_estimate_tokens = 40_000

    s.set_model(target_model, user_selected=user_selected)

    assert s.model == target_model
    assert (
        s.last_input_tokens,
        s.last_estimate_tokens,
    ) == expected
    assert s.model_manual is user_selected


def test_reset_context_calibration_is_idempotent() -> None:
    s = Session.new(
        workspace=_LOOP_TEST_WORKSPACE,
        model="m",
        model_manual=True,
    )
    s.messages = [{"role": "system", "content": "S"}]
    s.last_input_tokens = 80_000
    s.last_estimate_tokens = 40_000

    for _ in range(2):
        s.reset_context_calibration()
        assert s.last_input_tokens == 0
        assert s.last_estimate_tokens == 0
        assert loop_mod.compression.provider_ratio(s) == 1.0

    assert s.model == "m"
    assert s.model_manual
    assert s.messages == [{"role": "system", "content": "S"}]


@pytest.fixture(autouse=True)
def _isolated_precompress_policy(monkeypatch):
    monkeypatch.setattr(loop_mod.config, "MODEL_ROUTER_ENABLED", False)
    monkeypatch.setattr(
        loop_mod.compression._models,
        "SUMMARY_MODELS",
        {"m": "m"},
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("anthropic/claude-haiku-5.5", "anthropic/claude-haiku-5.5"),
        ("openai/gpt-6-luna", "openai/gpt-6-luna"),
        ("openai/gpt-6.2-sol", "openai/gpt-6-luna"),
        ("unknown/model", None),
    ],
)
def test_summary_model_policy(monkeypatch, model, expected):
    monkeypatch.setattr(
        loop_mod.compression._models,
        "SUMMARY_MODELS",
        {
            "anthropic/claude-haiku-5.5": "anthropic/claude-haiku-5.5",
            "openai/gpt-6-luna": "openai/gpt-6-luna",
            "openai/gpt-6.2-sol": "openai/gpt-6-luna",
        },
    )
    assert loop_mod.compression._summary_model_for(model) == expected


@pytest.mark.asyncio
async def test_disabled_summary_never_calls_llm(monkeypatch):
    monkeypatch.setattr(loop_mod.compression._models, "SUMMARY_MODELS", {})

    class _ForbiddenClient:
        async def chat(self, *args, **kwargs):
            pytest.fail("Суммаризация отключена, LLM-вызов запрещён")

    s = Session.new(
        workspace=_LOOP_TEST_WORKSPACE,
        model="m",
        model_manual=True,
    )
    s.messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "x" * 400_000},
        {"role": "assistant", "content": "Ответ"},
    ]
    original = [dict(m) for m in s.messages]

    assert await loop_mod.compression.compress(s, _ForbiddenClient()) is None
    assert s.messages == original
    assert s.summary_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("large_schemas", [False, True])
async def test_context_guard_without_summary(monkeypatch, large_schemas):
    monkeypatch.setattr(loop_mod.compression._models, "SUMMARY_MODELS", {})
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 60_000)

    class Registry(_Registry):
        def openai_schemas(self):
            if not large_schemas:
                return []
            return [
                {
                    "type": "function",
                    "function": {
                        "name": "test",
                        "description": "x" * 400_000,
                        "parameters": {"type": "object"},
                    },
                }
            ]

    class ForbiddenClient:
        async def chat(self, *args, **kwargs):
            pytest.fail("Запрос выше безопасного порога отправлен")

    async def forbidden_compress(*args, **kwargs):
        pytest.fail("Компрессия для модели отключена")

    monkeypatch.setattr(loop_mod.compression, "compress", forbidden_compress)

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m", model_manual=True)
    original = "x" * (100 if large_schemas else 400_000)
    s.messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": original},
        {"role": "assistant", "content": "Ответ"},
    ]

    result = await AgentLoop(
        client=ForbiddenClient(),
        registry=Registry(),
        session=s,
        events=_events(),
    ).run("Новая задача")

    assert result.error_message
    assert s.messages[1]["content"] == original
    assert s.summary_count == 0


@pytest.mark.asyncio
async def test_resume_after_successful_compression(monkeypatch):
    monkeypatch.setattr(loop_mod.compression, "soft_limit", lambda s: 60_000)
    events = []

    async def fake_compress(session, client, *, tools=None):
        events.append("compress")
        session.messages = [
            session.messages[0],
            {"role": "user", "content": "Резюме истории"},
            session.messages[-1],
        ]
        session.reset_context_calibration()
        session.summary_count += 1
        return loop_mod.compression.CompressionResult(
            messages_before=4,
            messages_after=3,
            tokens_before=100_000,
            tokens_after=100,
            summary_count=1,
        )

    monkeypatch.setattr(loop_mod.compression, "compress", fake_compress)

    class Client:
        async def chat(self, messages, **kwargs):
            events.append("chat")
            assert kwargs["context_estimate_tokens"] < 60_000
            return ChatResponse(
                message=AssistantMessage(content="готово", tool_calls=[]),
                usage=Usage(input_tokens=4000, output_tokens=5),
            )

    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m", model_manual=True)
    s.messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "x" * 400_000},
        {"role": "assistant", "content": "Ответ"},
    ]

    result = await AgentLoop(
        client=Client(),
        registry=_Registry(),
        session=s,
        events=_events(),
    ).run("Новая задача")

    assert events == ["compress", "chat"]
    assert not result.error_message
    assert s.summary_count == 1
    assert s.last_input_tokens == 4000


@pytest.mark.parametrize("version", [None, 1, 2])
def test_context_calibration_migration(version):
    s = Session.new(workspace=_LOOP_TEST_WORKSPACE, model="m")
    s.messages = [{"role": "user", "content": "Исходная история"}]
    s.last_input_tokens = 80_000
    s.last_estimate_tokens = 40_000
    data = s.to_dict()

    if version is None:
        data.pop("context_estimate_version", None)
    else:
        data["context_estimate_version"] = version

    restored = Session.from_dict(data)

    expected = (80_000, 40_000) if version == 2 else (0, 0)
    assert restored.context_estimate_version == 2
    assert (
        restored.last_input_tokens,
        restored.last_estimate_tokens,
    ) == expected
    assert restored.messages == s.messages
    assert restored.total_usage == s.total_usage


# A separate real workspace per test. Keep production locking enabled.
_LOOP_TEST_WORKSPACE = ""


@pytest.fixture(autouse=True)
def _isolate_loop_test_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "loop-workspace"
    workspace.mkdir()
    monkeypatch.setitem(globals(), "_LOOP_TEST_WORKSPACE", str(workspace))
