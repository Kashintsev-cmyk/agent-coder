"""Аварийное сжатие при огромном recent-блоке (Риск 1).

Обычная защита MIN_OLD_SHARE (20%) блокирует сжатие, когда old — малая
доля истории (огромный recent). Но если total >> soft_limit, это
единственное спасение: old будет копиться, пока не упрёмся. Аварийный
режим сжимает принудительно, но только если в old есть что сжимать
(>= EMERGENCY_MIN_OLD_TOKENS) — иначе «резюме от резюме» ради нуля.
"""

from __future__ import annotations

import pytest

from agent_coder.agent.compression import compress
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.llm.types import Usage


@pytest.fixture(autouse=True)
def _fixed_history_cap(monkeypatch):
    """Тесты рассчитаны на soft_limit ≈ 60K (см. комментарии в тестах).

    ``openai/gpt-5.6-luna`` в каталоге: context=0 → ``soft_limit`` =
    ``MAX_HISTORY_TOKENS``. Локальный .env содержит 60000 (B11.0 поднял
    дефолт, но .env перебивает); в CI-sim .env нет → 150000 → тест
    test_emergency_compress_when_total_far_over_soft («150K recent >> soft*2»)
    ломается. Фиксируем cap, чтобы файл не зависел от окружения.
    """
    monkeypatch.setattr("agent_coder.config.config.MAX_HISTORY_TOKENS", 60000)
    monkeypatch.setattr("agent_coder.config.config.MODEL_HISTORY_TOKEN_LIMITS", {})


class _FakeMessage:
    def __init__(self, content: str):
        self.content = content
        self.tool_calls: list = []


class _FakeResponse:
    def __init__(self, content: str, usage: Usage):
        self.message = _FakeMessage(content)
        self.usage = usage


class _FakeClient:
    def __init__(self, reply: str = "### Задача\n- x"):
        self.reply = reply
        self.calls: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return _FakeResponse(
            self.reply, Usage(input_tokens=100, output_tokens=20, cost=0.01)
        )


def _mk_session() -> Session:
    return Session.new(workspace="/tmp", model="openai/gpt-6-luna", mode=Mode.ACT)


@pytest.mark.asyncio
async def test_emergency_compress_when_total_far_over_soft() -> None:
    """old ~4k токенов (>=3000), recent огромный, total >> soft → сжимаем."""
    s = _mk_session()
    s.messages = [{"role": "system", "content": "S"}]
    # old: 10 пар (~5k токенов, >= EMERGENCY_MIN_OLD_TOKENS=3000)
    for i in range(10):
        s.messages.append({"role": "user", "content": f"задача {i} " + "x" * 1000})
        s.messages.append({"role": "assistant", "content": f"ответ {i} " + "y" * 1000})
    # recent: ровно 6 сообщений (find_cut min_recent=6), ~150k токенов > soft*2
    for _ in range(3):
        s.messages.append({"role": "user", "content": "z" * 100_000})
        s.messages.append({"role": "assistant", "content": "w" * 100_000})

    client = _FakeClient()
    comp = await compress(s, client)
    assert comp is not None, "аварийный режим должен сжать"
    assert len(client.calls) == 1
    # summary_count инкрементнут, recent сохранён
    assert s.summary_count == 1


@pytest.mark.asyncio
async def test_emergency_not_triggered_when_old_too_small() -> None:
    """old < EMERGENCY_MIN_OLD_TOKENS → даже при total >> soft пропускаем."""
    s = _mk_session()
    s.messages = [{"role": "system", "content": "S"}]
    # old: 10 пар, но крошечных (~50 токенов всего, < 3000)
    for i in range(10):
        s.messages.append({"role": "user", "content": f"u{i}"})
        s.messages.append({"role": "assistant", "content": f"a{i}"})
    # recent: ровно 6 сообщений, ~150k токенов > soft*2 — но old мал
    for _ in range(3):
        s.messages.append({"role": "user", "content": "z" * 100_000})
        s.messages.append({"role": "assistant", "content": "w" * 100_000})

    client = _FakeClient()
    comp = await compress(s, client)
    assert comp is None, "old слишком мал — сжатие бесполезно, пропускаем"
    assert len(client.calls) == 0


@pytest.mark.asyncio
async def test_normal_share_unaffected_by_emergency() -> None:
    """Обычный путь (share >= MIN_OLD_SHARE) не задет аварией."""
    s = _mk_session()
    s.messages = [{"role": "system", "content": "S"}]
    for i in range(14):
        s.messages.append({"role": "user", "content": f"задача {i}"})
        s.messages.append({"role": "assistant", "content": f"ответ {i}"})

    client = _FakeClient()
    comp = await compress(s, client)
    assert comp is not None
    assert len(client.calls) == 1


def _history_with_compacted_read(s, recent_size):
    s.messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "Прочитай a.py"},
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
            "content": (
                "[untrusted]\\n"
                "a.py (строки 1-10000 из 10000):\\n" + "x" * 480_000 + "\\n[/untrusted]"
            ),
        },
        {"role": "assistant", "content": "Файл прочитан."},
    ]
    for i in range(10):
        s.messages.extend(
            [
                {"role": "user", "content": f"Вопрос {i}"},
                {"role": "assistant", "content": f"Ответ {i}"},
            ]
        )
    for _ in range(3):
        s.messages.extend(
            [
                {"role": "user", "content": "z" * recent_size},
                {"role": "assistant", "content": "w" * recent_size},
            ]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("recent_size", [10_000, 100_000])
async def test_compacted_old_history_does_not_trigger_summary(
    recent_size,
):
    from copy import deepcopy

    from agent_coder.agent import compression
    from agent_coder.agent.loop import project_history

    s = _mk_session()
    _history_with_compacted_read(s, recent_size)
    original = deepcopy(s.messages)

    cut = compression.find_cut(s.messages)
    assert cut is not None

    projected = project_history(
        s.messages,
        tool_result_meta=s.tool_result_meta,
    )

    raw_old = compression.estimate_tokens(s.messages[1:cut])
    projected_old = compression.estimate_tokens(projected[1:cut])
    projected_total = compression.estimate_tokens(projected)

    assert raw_old > 100_000
    assert projected_old < compression.EMERGENCY_MIN_OLD_TOKENS
    assert projected_old / projected_total < compression.MIN_OLD_SHARE

    if recent_size == 100_000:
        assert projected_total > (
            compression.soft_limit(s) * compression.EMERGENCY_SOFT_FACTOR
        )

    client = _FakeClient()
    assert await compress(s, client) is None
    assert client.calls == []
    assert s.summary_count == 0
    assert s.messages == original


def test_document_preflight_uses_compacted_history(monkeypatch):
    from copy import deepcopy

    from agent_coder.agent import compression

    monkeypatch.setattr(compression, "soft_limit", lambda s: 60_000)

    s = _mk_session()
    _history_with_compacted_read(s, 100)
    original = deepcopy(s.messages)

    assert compression.estimate_tokens(s.messages) > 100_000

    assert not compression.would_exceed_soft_limit(s, "Небольшой документ")
    assert compression.would_exceed_soft_limit(s, "d" * 300_000)

    assert s.messages == original


@pytest.mark.parametrize(
    ("actual", "previous", "current", "expected"),
    [
        (90_000, 30_000, 30_000, 90_000),
        (90_000, 30_000, 40_000, 110_000),
        (90_000, 30_000, 10_000, 50_000),
        (60_000, 40_000, 20_000, 30_000),
        (10_000, 40_000, 40_000, 20_000),
        (90_000, 0, 10_000, 90_000),
        (0, 0, 10_000, 10_000),
        (0, 40_000, 10_000, 10_000),
    ],
)
def test_effective_context_calibration(actual, previous, current, expected):
    from agent_coder.agent.compression import effective_context_tokens

    s = _mk_session()
    s.last_input_tokens = actual
    s.last_estimate_tokens = previous

    assert effective_context_tokens(s, current) == expected

    assert s.last_input_tokens == actual
    assert s.last_estimate_tokens == previous
