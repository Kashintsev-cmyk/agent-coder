"""Метрики задачи, прогона и сессии."""

from __future__ import annotations

import hashlib
import logging

from agent_coder.agent.session import Session
from agent_coder.llm.types import Usage

logger = logging.getLogger("agent_coder.agent.loop")


def _usage_tokens(usage: Usage) -> int:
    """Токены задачи: prompt + completion."""
    return usage.input_tokens + usage.output_tokens


def log_task_metrics(
    session: Session, *, iterations: int, verifications: int, task_tokens: int
) -> None:
    """Итоговая машиночитаемая строка задачи (key=value, как tool_call)."""
    from agent_coder.llm.telemetry import current_run

    telemetry = current_run.get()
    if telemetry is not None and telemetry.metrics_logged:
        return

    stats = session.tool_stats
    calls = sum(int(stat.get("calls", 0)) for stat in stats.values())
    errors = sum(int(stat.get("errors", 0)) for stat in stats.values())
    duration_sum = sum(
        float(stat.get("duration_ms_sum", 0.0)) for stat in stats.values()
    )
    usage = session.total_usage
    llm_calls = telemetry.task_totals("calls") if telemetry is not None else None
    llm_attempts = telemetry.task_totals("attempts") if telemetry is not None else None
    calls_str = (
        ",".join(f"{k}:{v}" for k, v in sorted(llm_calls.items()))
        if isinstance(llm_calls, dict) and llm_calls
        else "-"
    )
    attempts_str = (
        ",".join(f"{k}:{v}" for k, v in sorted(llm_attempts.items()))
        if isinstance(llm_attempts, dict) and llm_attempts
        else "-"
    )
    state = (
        telemetry.task_state
        if telemetry is not None and telemetry.task_state is not None
        else session.task_state
    )
    baseline = state.get("metrics_baseline", {})
    task_id = str(state.get("id", "")) or "-"

    task_cost = usage.cost - float(state.get("started_cost", usage.cost))

    task_tool_calls = calls - int(baseline.get("tool_calls", calls))
    task_tool_errors = errors - int(baseline.get("tool_errors", errors))

    run_calls = sum(telemetry.calls.values()) if telemetry else 0
    run_attempts = sum(telemetry.attempts.values()) if telemetry else 0

    logger.info(
        "task_metrics session_id=%s iterations=%d tool_calls=%d "
        "error_rate=%.2f avg_tool_ms=%d tools=%s tokens_in=%d tokens_out=%d "
        "cached=%d tokens_task=%d cost=%.4f verifications=%d "
        "llm_calls=%s llm_attempts=%s "
        "task_id=%s run_id=%s session_fp=%s metrics_partial=%s "
        "task_cost=%.4f task_tokens_in=%d task_tokens_out=%d "
        "task_cache_read=%d task_cache_write=%d task_reasoning=%d "
        "task_tool_calls=%d task_tool_errors=%d "
        "task_llm_calls=%d task_llm_attempts=%d "
        "run_llm_calls=%d run_llm_attempts=%d run_iterations=%d "
        "session_cost=%.4f session_tokens_in=%d "
        "session_tokens_out=%d session_tool_calls=%d",
        session.id,
        iterations,
        calls,
        (errors / calls) if calls else 0.0,
        round(duration_sum / calls) if calls else 0,
        ",".join(
            f"{name}:{int(stat.get('calls', 0))}"
            for name, stat in sorted(stats.items())
        )
        or "-",
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        task_tokens,
        usage.cost,
        verifications,
        calls_str,
        attempts_str,
        task_id,
        telemetry.run_id if telemetry is not None else "-",
        hashlib.sha256(session.id.encode("utf-8")).hexdigest()[:12],
        str(baseline.get("partial", True)).lower(),
        task_cost,
        usage.input_tokens - int(baseline.get("input_tokens", usage.input_tokens)),
        usage.output_tokens - int(baseline.get("output_tokens", usage.output_tokens)),
        usage.cache_read_tokens
        - int(baseline.get("cache_read_tokens", usage.cache_read_tokens)),
        usage.cache_write_tokens
        - int(baseline.get("cache_write_tokens", usage.cache_write_tokens)),
        usage.reasoning_tokens
        - int(baseline.get("reasoning_tokens", usage.reasoning_tokens)),
        task_tool_calls,
        task_tool_errors,
        sum(llm_calls.values()) if llm_calls else 0,
        sum(llm_attempts.values()) if llm_attempts else 0,
        run_calls,
        run_attempts,
        iterations,
        usage.cost,
        usage.input_tokens,
        usage.output_tokens,
        calls,
    )
    if telemetry is not None:
        telemetry.metrics_logged = True
