"""F9: агрегаты /stats и итоговая строка task_metrics."""

from __future__ import annotations

from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session, format_stats
from agent_coder.llm.types import Usage


def _session() -> Session:
    return Session.new(workspace="/tmp", model="m", mode=Mode.ACT)


def test_format_stats_without_tool_calls() -> None:
    session = _session()
    session.add_usage(Usage(input_tokens=100, output_tokens=20, cost=0.5))

    text = format_stats(session)

    assert f"Сессия {session.id}" in text
    assert "Запросов: 1" in text
    assert "in 100 / out 20" in text
    assert "Инструменты: вызовов не было" in text


def test_format_stats_lists_tool_aggregates() -> None:
    session = _session()
    session.add_usage(
        Usage(input_tokens=1000, output_tokens=200, cache_read_tokens=800, cost=1.5)
    )
    session.record_tool_call("run_command", duration_ms=120.0)
    session.record_tool_call("run_command", duration_ms=80.0, error=True)
    session.record_tool_call("read_file", duration_ms=40.0)

    text = format_stats(session)

    assert "Инструменты: 3 вызовов, ошибок 1" in text
    assert "· run_command: 2 (ошибок 1, ~100 мс)" in text
    assert "· read_file: 1 (ошибок 0, ~40 мс)" in text
    # Сортировка по числу вызовов: самый частый инструмент — первым.
    assert text.index("run_command") < text.index("read_file")


def test_tool_stats_survive_session_roundtrip() -> None:
    session = _session()
    session.record_tool_call("search", duration_ms=10.0)
    restored = Session.from_dict(session.to_dict())
    assert restored.tool_stats["search"]["calls"] == 1
    assert restored.tool_stats["search"]["duration_ms_sum"] == 10.0


def test_legacy_session_without_tool_stats_loads() -> None:
    data = _session().to_dict()
    data.pop("tool_stats", None)
    restored = Session.from_dict(data)
    assert restored.tool_stats == {}
