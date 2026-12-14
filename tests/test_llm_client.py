"""Тесты сборки kwargs для chat.completions.create (_build_request_kwargs)."""

from __future__ import annotations

import hashlib
import logging
from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, APIError, APITimeoutError, RateLimitError

from agent_coder.config import config
from agent_coder.llm.client import (
    LLMClient,
    _apply_cache_anchor,
    _build_request_kwargs,
    _system_prompt_fingerprint,
)
from agent_coder.llm.types import LLMError


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["[]", "null", "42", '"text"', "{broken"])
async def test_chat_marks_invalid_tool_arguments(monkeypatch, arguments):
    tc = SimpleNamespace(
        id="call-1", function=SimpleNamespace(name="run_checks", arguments=arguments)
    )
    message = SimpleNamespace(content=None, tool_calls=[tc], model_extra={})

    async def create(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    client = LLMClient()
    monkeypatch.setattr(
        client,
        "_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    response = await client.chat(messages=[], model="test/model")
    call = response.message.tool_calls[0]
    assert call.argument_error
    assert call.arguments["_raw"] == arguments


def test_system_prompt_fingerprint_is_stable_and_content_safe():
    secret_prompt = "PRIVATE_SYSTEM_PROMPT"
    messages = [{"role": "system", "content": secret_prompt}]

    fingerprint = _system_prompt_fingerprint(messages)

    assert fingerprint == _system_prompt_fingerprint(messages)
    assert len(fingerprint) == 16
    assert secret_prompt not in fingerprint
    assert (
        _system_prompt_fingerprint([{"role": "system", "content": "different prompt"}])
        != fingerprint
    )
    assert _system_prompt_fingerprint([]) == "-"


@pytest.mark.asyncio
async def test_chat_logs_correlated_safe_context_diagnostics(monkeypatch, caplog):
    from agent_coder.llm.telemetry import RunTelemetry, current_run

    telemetry = RunTelemetry()
    telemetry.bind_task({"id": "test-task-id"})
    telemetry.iterations = 4
    prompt = "PRIVATE_SYSTEM_PROMPT"
    session_id = "private-session-id"
    message = SimpleNamespace(content="ok", tool_calls=[], model_extra={})

    async def create(**kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=None,
            provider="test-provider",
            id="response-id",
            service_tier="default",
        )

    client = LLMClient()
    monkeypatch.setattr(
        client,
        "_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )

    token = current_run.set(telemetry)
    try:
        with caplog.at_level(logging.INFO, logger="agent_coder.llm.client"):
            await client.chat(
                messages=[{"role": "system", "content": prompt}],
                model="test/model",
                session_id=session_id,
                summary_count=3,
                source="loop",
                task_id="test-task-id",
                trigger="verification_reminder",
                context_estimate_tokens=1234,
                compacted_reads=2,
                compacted_results=5,
                compacted_chars_saved=12000,
                compacted_tokens_est=3100,
            )
    finally:
        current_run.reset(token)

    assert telemetry.calls == {"loop": 1}
    assert telemetry.attempts == {"loop": 1}
    assert telemetry.task_totals("calls") == {"loop": 1}
    assert telemetry.task_totals("attempts") == {"loop": 1}

    request_line, response_line = [
        record.getMessage()
        for record in caplog.records
        if "LLM →" in record.getMessage() or "LLM ←" in record.getMessage()
    ]
    request_id = request_line.split("request_id=", 1)[1].split()[0]
    assert f"request_id={request_id}" in response_line
    session_fp = hashlib.sha256(session_id.encode()).hexdigest()[:12]
    system_fp = _system_prompt_fingerprint([{"role": "system", "content": prompt}])
    assert f"session_fp={session_fp}" in request_line
    assert f"session_fp={session_fp}" in response_line
    assert f"system_fp={system_fp}" in request_line
    assert f"system_fp={system_fp}" in response_line
    assert "summary_count=3" in request_line
    assert "summary_count=3" in response_line
    assert "context_est=1234" in request_line
    assert "context_est=1234" in response_line
    assert "compacted_reads=2" in request_line
    assert "compacted_reads=2" in response_line
    for line in (request_line, response_line):
        assert "compacted_results=5" in line
        assert "compacted_chars_saved=12000" in line
        assert "compacted_tokens_est=3100" in line
    assert "model=test/model" in response_line
    assert "provider=test-provider" in response_line
    for line in (request_line, response_line):
        assert "task_id=test-task-id" in line
        assert f"run_id={telemetry.run_id}" in line
        assert "trigger=verification_reminder" in line
        assert "iteration=4" in line

    assert "attempts=1" in response_line
    assert "finish_reason=-" in response_line
    duration = response_line.split("duration_ms=", 1)[1].split()[0]
    assert int(duration) >= 0
    assert prompt not in caplog.text
    assert session_id not in caplog.text


@pytest.mark.asyncio
async def test_chat_rejects_response_without_choices(monkeypatch, caplog):
    async def create(**kwargs):
        return SimpleNamespace(
            choices=None,
            id="rai-test-id",
            model="test/model",
            service_tier="flex",
            usage=None,
            model_extra={"provider_error": "PRIVATE_RESPONSE_BODY"},
        )

    client = LLMClient()
    fake = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(client, "_client", fake)

    with pytest.raises(LLMError, match="вернул пустой ответ") as exc_info:
        await client.chat(messages=[], model="test/model")

    assert not exc_info.value.retryable
    diagnostic = caplog.text
    assert "response_id=rai-test-id" in diagnostic
    assert "LLM failed request_id=" in diagnostic
    assert "error_type=missing_choices" in diagnostic
    assert "attempts=1" in diagnostic
    assert "duration_ms=" in diagnostic
    assert "response_model=test/model" in diagnostic
    assert "tier=flex" in diagnostic
    assert "choices_type=NoneType" in diagnostic
    assert "provider_error" in diagnostic
    assert "PRIVATE_RESPONSE_BODY" not in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 402, 403, 429, 503])
async def test_flex_errors_never_switch_to_default(monkeypatch, status):
    request = httpx.Request("POST", "https://api.example/chat/completions")
    calls = []
    monkeypatch.setattr(config, "MAX_RETRIES", 2)

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr("asyncio.sleep", no_sleep)

    async def create(**kwargs):
        calls.append(kwargs.copy())
        response = httpx.Response(status, request=request)
        if status == 429:
            raise RateLimitError("rate limited", response=response, body=None)
        error = APIError("provider error", request=request, body=None)
        error.status_code = status
        raise error

    client = LLMClient()
    monkeypatch.setattr(
        client,
        "_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    expected = LLMError if status == 402 else APIError
    with pytest.raises(expected) as exc_info:
        await client.chat(messages=[], model="test/model", service_tier="flex")
    assert len(calls) == (2 if status in (429, 503) else 1)
    assert all(call["service_tier"] == "flex" for call in calls)
    assert client.calls["unknown"] == 1
    assert client.attempts["unknown"] == len(calls)
    if status == 402:
        assert exc_info.value.code == 402
        assert isinstance(exc_info.value.__cause__, APIError)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [APIConnectionError, APITimeoutError])
async def test_flex_network_retry_preserves_tier(monkeypatch, error_type):
    request = httpx.Request("POST", "https://api.example/chat/completions")
    calls = []
    monkeypatch.setattr(config, "MAX_RETRIES", 2)

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr("asyncio.sleep", no_sleep)

    async def create(**kwargs):
        calls.append(kwargs.copy())
        raise error_type(request=request)

    client = LLMClient()
    monkeypatch.setattr(
        client,
        "_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    with pytest.raises(error_type):
        await client.chat(messages=[], model="test/model", service_tier="flex")
    assert len(calls) == 2
    assert all(call["service_tier"] == "flex" for call in calls)


def test_minimal(monkeypatch):
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 0)
    kw = _build_request_kwargs("m", [{"role": "user", "content": "x"}])
    assert kw == {
        "model": "m",
        "messages": [{"role": "user", "content": "x"}],
    }


def test_positive_config_output_limit(monkeypatch):
    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 32768)
    kw = _build_request_kwargs("m", [])
    assert kw["max_tokens"] == 32768


def test_max_tokens_explicit_overrides_default():
    kw = _build_request_kwargs("m", [], max_tokens=1234)
    assert kw["max_tokens"] == 1234


def test_max_tokens_explicit_is_capped_by_endpoint_limit(monkeypatch):
    from agent_coder.model_catalog import catalog

    monkeypatch.setattr(
        catalog,
        "get",
        lambda model: SimpleNamespace(max_completion_tokens=131_072),
    )
    kw = _build_request_kwargs("known/model", [], max_tokens=200_000)
    assert kw["max_tokens"] == 131_072


def test_max_tokens_default_is_capped_by_endpoint_limit(monkeypatch):
    from agent_coder.model_catalog import catalog

    monkeypatch.setattr(config, "MAX_OUTPUT_TOKENS", 200_000)
    monkeypatch.setattr(
        catalog,
        "get",
        lambda model: SimpleNamespace(max_completion_tokens=131_072),
    )
    kw = _build_request_kwargs("known/model", [])
    assert kw["max_tokens"] == 131_072


def test_max_tokens_remains_uncapped_when_endpoint_limit_unknown(monkeypatch):
    from agent_coder.model_catalog import catalog

    monkeypatch.setattr(catalog, "get", lambda model: None)
    kw = _build_request_kwargs("unknown/model", [], max_tokens=200_000)
    assert kw["max_tokens"] == 200_000


def test_max_tokens_zero_disables_limit():
    """0 — осознанно не отправлять (доверяем дефолту провайдера)."""
    kw = _build_request_kwargs("m", [], max_tokens=0)
    assert "max_tokens" not in kw


def test_with_tools_and_tool_choice():
    kw = _build_request_kwargs(
        "m",
        [],
        tools=[{"type": "function"}],
        tool_choice="auto",
    )
    assert kw["tools"] == [{"type": "function"}]
    assert kw["tool_choice"] == "auto"


def test_temperature_zero_is_passed():
    # 0.0 — валидное значение, не должно теряться как falsy
    kw = _build_request_kwargs("m", [], temperature=0.0)
    assert kw["temperature"] == 0.0


def test_reasoning_effort_medium(monkeypatch):
    from agent_coder.llm import client

    monkeypatch.setattr(client, "_supports", lambda model, capability: True)
    kw = _build_request_kwargs("m", [], reasoning_effort="medium")
    assert kw["extra_body"]["reasoning"] == {"effort": "medium"}


def test_reasoning_effort_none_passed():
    kw = _build_request_kwargs(
        "deepseek/deepseek-v4.1-flash-1017", [], reasoning_effort="none"
    )
    assert kw["extra_body"]["reasoning"] == {"effort": "none"}
    assert "thinking" not in kw["extra_body"]


def test_reasoning_effort_empty_skipped():
    kw = _build_request_kwargs("m", [], reasoning_effort="")
    assert "reasoning" not in kw.get("extra_body", {})


def test_web_search_on(monkeypatch):
    # plugins — расширение RouterAI, SDK его в top-level не принимает
    # (живой прогон 2026-11-21: TypeError «unexpected keyword argument").
    # Настройки фиксируем явно для независимости от .env.
    monkeypatch.setattr(config, "WEB_SEARCH_ENGINE", "native")
    monkeypatch.setattr(config, "WEB_SEARCH_MAX_RESULTS", 5)
    kw = _build_request_kwargs("m", [], web_search=True)
    assert kw["extra_body"]["plugins"] == [
        {"id": "web", "engine": "native", "max_results": 5}
    ]
    assert "plugins" not in kw


def test_web_search_engine_comes_from_config(monkeypatch):
    """Движок не захардкожен: exa из конфига уходит в запрос как exa."""
    monkeypatch.setattr(config, "WEB_SEARCH_ENGINE", "exa")
    kw = _build_request_kwargs("m", [], web_search=True)
    assert kw["extra_body"]["plugins"][0]["engine"] == "exa"


def test_web_search_off_no_plugins():
    kw = _build_request_kwargs("m", [])
    assert "plugins" not in kw
    kw2 = _build_request_kwargs("m", [], web_search=False)
    assert "plugins" not in kw2


def test_all_options_together(monkeypatch):
    from agent_coder.llm import client

    monkeypatch.setattr(client, "_supports", lambda model, capability: True)
    kw = _build_request_kwargs(
        "m",
        [],
        tools=[{"type": "function"}],
        tool_choice="required",
        temperature=0.2,
        reasoning_effort="high",
        web_search=True,
    )
    assert kw["model"] == "m"
    assert kw["tools"] == [{"type": "function"}]
    assert kw["tool_choice"] == "required"
    assert kw["temperature"] == 0.2
    assert kw["extra_body"]["reasoning"] == {"effort": "high"}
    assert kw["extra_body"]["plugins"][0]["id"] == "web"


def test_service_tier_default_sent_explicitly():
    kw = _build_request_kwargs("m", [], service_tier="default")
    assert kw["service_tier"] == "default"


def test_service_tier_empty_skipped():
    kw = _build_request_kwargs("m", [], service_tier="")
    assert "service_tier" not in kw


def test_service_tier_none_skipped():
    kw = _build_request_kwargs("m", [])
    assert "service_tier" not in kw


def test_service_tier_flex_passed():
    kw = _build_request_kwargs("m", [], service_tier="flex")
    assert kw["service_tier"] == "flex"


def test_service_tier_priority_passed():
    kw = _build_request_kwargs("m", [], service_tier="priority")
    assert kw["service_tier"] == "priority"


def test_all_with_service_tier(monkeypatch):
    from agent_coder.llm import client

    monkeypatch.setattr(client, "_supports", lambda model, capability: True)
    kw = _build_request_kwargs(
        "m",
        [],
        reasoning_effort="medium",
        web_search=True,
        service_tier="flex",
    )
    assert kw["extra_body"]["reasoning"] == {"effort": "medium"}
    assert kw["extra_body"]["plugins"][0]["id"] == "web"
    assert kw["service_tier"] == "flex"


def test_verbosity_skipped_when_empty():
    kw = _build_request_kwargs("m", [])
    assert "verbosity" not in kw
    kw2 = _build_request_kwargs("m", [], verbosity="")
    assert "verbosity" not in kw2


def test_verbosity_passed():
    kw = _build_request_kwargs("m", [], verbosity="low")
    assert kw["verbosity"] == "low"


def test_verbosity_max():
    kw = _build_request_kwargs("m", [], verbosity="max")
    assert kw["verbosity"] == "max"


def test_temperature_default_passed_by_loop():
    """Проверка, что loop передаёт temperature=config.TEMPERATURE.

    Здесь — просто sanity-check на чистую функцию; фактическая передача
    проверяется интеграционно через loop.run.
    """
    from agent_coder.config import config

    kw = _build_request_kwargs("m", [], temperature=config.TEMPERATURE)
    assert kw["temperature"] == config.TEMPERATURE
    assert 0.0 <= kw["temperature"] <= 2.0


def test_session_id_sets_extra_headers():
    """Sticky-роутинг: session_id -> extra_headers['x-session-id']."""
    kw = _build_request_kwargs("m", [], session_id="sess-42")
    assert kw["extra_headers"] == {"x-session-id": "sess-42"}


def test_session_id_empty_skips_headers():
    kw = _build_request_kwargs("m", [])
    assert "extra_headers" not in kw
    kw2 = _build_request_kwargs("m", [], session_id="")
    assert "extra_headers" not in kw2


def _msgs():
    return [
        {"role": "system", "content": "S stable"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "res"},
        {"role": "user", "content": "[WORK_STATE] volatile"},
    ]


def test_cache_anchor_skips_volatile_tail():
    """stable_count=4: якорь на индексе 3, хвост (4) не тронут."""
    out = _apply_cache_anchor(_msgs(), stable_count=4)
    assert out[3]["content"] == [
        {"type": "text", "text": "res", "cache_control": {"type": "ephemeral"}}
    ]
    assert out[4]["content"] == "[WORK_STATE] volatile"
    assert "cache_control" not in str(out[4])


def test_cache_anchor_does_not_mutate_input():
    """История сессии (session.messages) не должна мутировать."""
    src = _msgs()
    snapshot = [dict(m) for m in src]
    _apply_cache_anchor(src, stable_count=4)
    assert src == snapshot
    assert isinstance(src[3]["content"], str)


def test_cache_anchor_none_covers_whole_request():
    """stable_count=None (хвоста нет) — якорь на последнем сообщении."""
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "u"}]
    out = _apply_cache_anchor(msgs, stable_count=None)
    assert out[-1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert isinstance(out[0]["content"], str)


def test_cache_anchor_skips_empty_content():
    """assistant с tool_calls: content=None — кэшировать нечего, берём выше."""
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "user", "content": "[WORK_STATE] x"},
    ]
    out = _apply_cache_anchor(msgs, stable_count=3)
    assert isinstance(out[1]["content"], list)
    assert out[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert out[2]["content"] is None


def test_cache_anchor_multimodal_block():
    """Список блоков: cache_control — на последний text-блок."""
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "t"},
                {"type": "image_url", "image_url": {"url": "data:..."}},
            ],
        },
        {"role": "user", "content": "[WORK_STATE] v"},
    ]
    out = _apply_cache_anchor(msgs, stable_count=1)
    blocks = out[0]["content"]
    assert blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in blocks[1]
    # исходные блоки не мутированы
    assert "cache_control" not in msgs[0]["content"][0]


def test_cache_anchor_empty_and_zero():
    """Пустой вход и stable_count<=0 — no-op, без падения."""
    assert _apply_cache_anchor([], stable_count=3) == []
    msgs = [{"role": "user", "content": "x"}]
    assert _apply_cache_anchor(msgs, stable_count=0) is msgs


def test_cache_anchor_is_idempotent():
    """Повторный вызов не дублирует cache_control в блоке."""
    once = _apply_cache_anchor(_msgs(), stable_count=4)
    twice = _apply_cache_anchor(once, stable_count=4)
    assert twice[3]["content"] == once[3]["content"]


def test_reasoning_none_claude_maps_to_low():
    kw = _build_request_kwargs("anthropic/claude-opus-5.5", [], reasoning_effort="none")
    assert kw["extra_body"]["reasoning"]["effort"] == "low"


def test_reasoning_xhigh_claude_passes_through():
    kw = _build_request_kwargs(
        "anthropic/claude-opus-5.5", [], reasoning_effort="xhigh"
    )
    assert kw["extra_body"]["reasoning"]["effort"] == "xhigh"


def test_reasoning_none_sol_maps_to_low():
    # Probe 2026-12-08: Sol + none → RouterAI возвращает {"error": ...}.
    # Клиент страхует: none → low (по аналогии с Claude 5.5).
    kw = _build_request_kwargs("openai/gpt-6.2-sol", [], reasoning_effort="none")
    assert kw["extra_body"]["reasoning"]["effort"] == "low"


def test_reasoning_none_luna_passes_through():
    kw = _build_request_kwargs("openai/gpt-6-luna", [], reasoning_effort="none")
    assert kw["extra_body"]["reasoning"]["effort"] == "none"


def test_reasoning_xhigh_gpt6_passes_through():
    kw = _build_request_kwargs("openai/gpt-6.2-sol", [], reasoning_effort="xhigh")
    assert kw["extra_body"]["reasoning"]["effort"] == "xhigh"


def test_claude_no_temperature():
    kw = _build_request_kwargs("anthropic/claude-haiku-5.5", [], temperature=0.0)
    assert "temperature" not in kw


@pytest.mark.asyncio
async def test_chat_preserves_finish_reason(monkeypatch):
    message = SimpleNamespace(content="partial", tool_calls=[], model_extra={})

    async def create(**kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="length")],
            usage=None,
        )

    client = LLMClient()
    monkeypatch.setattr(
        client,
        "_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    response = await client.chat(messages=[], model="test/model")
    assert response.finish_reason == "length"


def test_web_search_luna_pins_openai():
    kw = _build_request_kwargs("openai/gpt-6-luna", [], web_search=True)
    assert kw["extra_body"]["provider"] == {
        "order": ["OpenAI"],
        "allow_fallbacks": False,
    }


def test_web_search_does_not_change_regular_luna_provider(monkeypatch):
    from agent_coder.llm import client

    monkeypatch.setattr(client, "get_profile", lambda model: {})
    kw = _build_request_kwargs("openai/gpt-6-luna", [], web_search=False)
    assert "provider" not in kw.get("extra_body", {})
    assert "plugins" not in kw.get("extra_body", {})
