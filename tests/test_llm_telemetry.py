"""Регрессионные тесты изоляции и накопления LLM-телеметрии."""

import asyncio
import json

import pytest

from agent_coder.llm.telemetry import (
    RunTelemetry,
    current_run,
    record_attempt,
    record_call,
)


def test_nested_sources_and_failed_attempts():
    state = {"id": "task-1"}
    telemetry = RunTelemetry()
    telemetry.bind_task(state)
    token = current_run.set(telemetry)
    try:
        record_call("loop")
        record_attempt("loop")
        record_call("compress")
        record_attempt("compress")
        record_call("web_search")
        record_attempt("web_search")
        record_attempt("web_search")
    finally:
        current_run.reset(token)

    assert telemetry.calls == {"loop": 1, "compress": 1, "web_search": 1}
    assert telemetry.attempts == {"loop": 1, "compress": 1, "web_search": 2}
    assert telemetry.task_totals("calls") == telemetry.calls
    assert telemetry.task_totals("attempts") == telemetry.attempts


def test_continuation_preserves_task_totals():
    first = RunTelemetry()
    first.bind_task({"id": "task-1"})
    first.record("calls", "loop")
    first.record("attempts", "loop")

    # Имитируем сохранение и загрузку сессии.
    restored = json.loads(json.dumps(first.task_state))

    second = RunTelemetry()
    second.bind_task(restored)
    second.record("calls", "web_search")
    second.record("attempts", "web_search")
    second.record("attempts", "web_search")

    assert first.run_id != second.run_id
    assert second.calls == {"web_search": 1}
    assert second.task_totals("calls") == {"loop": 1, "web_search": 1}
    assert second.task_totals("attempts") == {"loop": 1, "web_search": 2}


def test_task_state_reference_survives_end_task():
    state = {"id": "task-1"}
    telemetry = RunTelemetry()
    telemetry.bind_task(state)
    telemetry.record("calls", "loop")

    # Session.end_task() заменяет словарь новым.
    state = {}

    assert state == {}
    assert telemetry.task_state["id"] == "task-1"
    assert telemetry.task_totals("calls") == {"loop": 1}


@pytest.mark.asyncio
async def test_concurrent_runs_are_isolated():
    async def run(source):
        telemetry = RunTelemetry()
        telemetry.bind_task({"id": source})
        token = current_run.set(telemetry)
        try:
            record_call(source)
            await asyncio.sleep(0)
            record_attempt(source)
            return telemetry
        finally:
            current_run.reset(token)

    first, second = await asyncio.gather(run("loop"), run("web_search"))

    assert first.calls == {"loop": 1}
    assert first.attempts == {"loop": 1}
    assert second.calls == {"web_search": 1}
    assert second.attempts == {"web_search": 1}
    assert first.run_id != second.run_id


def test_context_restored_after_exception():
    previous = current_run.get()
    telemetry = RunTelemetry()
    token = current_run.set(telemetry)

    with pytest.raises(RuntimeError):
        try:
            record_call("loop")
            raise RuntimeError("test")
        finally:
            current_run.reset(token)

    assert current_run.get() is previous
    assert telemetry.calls == {"loop": 1}


def test_calls_outside_run_are_safe():
    token = current_run.set(None)
    try:
        record_call("loop")
        record_attempt("loop")
        assert current_run.get() is None
    finally:
        current_run.reset(token)
