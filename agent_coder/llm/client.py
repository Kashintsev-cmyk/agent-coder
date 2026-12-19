"""LLM-клиент с поддержкой tool calls и точной стоимости от RouterAI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
import uuid
from collections import Counter
from datetime import UTC
from typing import Any

import httpx
from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AsyncOpenAI,
    RateLimitError,
)

from agent_coder.config import config
from agent_coder.llm.profiles import get_profile
from agent_coder.llm.types import (
    AssistantMessage,
    ChatResponse,
    LLMError,
    ToolCall,
    Usage,
)
from agent_coder.log_safety import SecretFilter, strip_dsml

logger = logging.getLogger(__name__)
logger.addFilter(SecretFilter())


def _safe_log_text(value: Any, limit: int = 120) -> str:
    """Ограничить scalar metadata для логов, удалив управляющие символы."""
    if not isinstance(value, str):
        return "-"
    return "".join(ch for ch in value if ch.isprintable())[:limit] or "-"


def _system_prompt_fingerprint(messages: list[dict[str, Any]]) -> str:
    """Короткий отпечаток system prompt без записи его содержимого в логи."""
    system = next((m for m in messages if m.get("role") == "system"), None)
    if system is None:
        return "-"
    payload = json.dumps(
        system.get("content"), ensure_ascii=False, sort_keys=True, default=str
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _apply_cache_anchor(
    messages: list[dict[str, Any]],
    stable_count: int | None,
) -> list[dict[str, Any]]:
    """Поставить cache_control на последнее СТАБИЛЬНОЕ сообщение.

    Почему не top-level `cache_control` (probe RouterAI 2026-11-20):

    - top-level `extra_body.cache_control` ставит точку кэша в КОНЕЦ
      запроса. Пока волатильные блоки ([WORK_STATE], [ПРОЧИТАННЫЕ ФАЙЛЫ])
      лежали в начале system, конец запроса приходился на стабильную
      историю — кэш попадал. После выноса этих блоков в хвост точка
      попала на волатильный хвост: каждый turn уникален, cache=0
      (замер: 0/0/0 против 4200/4199 — 27 запросов подряд с промахом).
    - breakpoint в `content` последнего стабильного сообщения даёт
      попадание на всём стабильном префиксе, а хвост после него кэш не
      ломает.

    `stable_count` — сколько ведущих сообщений стабильны (история сессии
    без волатильного хвоста). None — считаем стабильным всё.

    Возвращает НОВЫЙ список: исходные сообщения (история сессии) не
    мутируются, иначе точка кэша осела бы в session.messages.
    """
    if not messages:
        return messages
    end = len(messages) if stable_count is None else min(stable_count, len(messages))
    if end <= 0:
        return messages

    # Ближайшее к концу стабильной части сообщение с непустым content:
    # у assistant с tool_calls content=None, у него кэшировать нечего.
    idx = None
    for i in range(end - 1, -1, -1):
        if messages[i].get("content"):
            idx = i
            break
    if idx is None:
        return messages

    anchor = dict(messages[idx])
    content = anchor["content"]
    marker = {"type": "ephemeral"}

    if isinstance(content, str):
        anchor["content"] = [{"type": "text", "text": content, "cache_control": marker}]
    elif isinstance(content, list) and content:
        blocks = [dict(b) if isinstance(b, dict) else b for b in content]
        for block in reversed(blocks):
            if isinstance(block, dict) and block.get("type") == "text":
                block["cache_control"] = marker
                break
        else:
            if isinstance(blocks[-1], dict):
                blocks[-1]["cache_control"] = marker
        anchor["content"] = blocks
    else:
        return messages

    out = list(messages)
    out[idx] = anchor
    return out


def _supports(model: str, capability: str) -> bool | None:
    """Принимает ли модель параметр ``capability`` (по каталогу).

    ``None`` означает, что модель отсутствует в каталоге. Reasoning-параметр
    отправляется только при явном ``True``.

    Импорт ленивый: ``model_catalog`` тянет ``config`` и ``models``, а
    ``client`` импортируется из ``agent``-слоя — модульная зависимость на
    уровне импорта не нужна.
    """
    try:
        from agent_coder.model_catalog import catalog
    except Exception:  # pragma: no cover — каталог обязан импортироваться
        return None
    info = catalog.get(model)
    if info is None:
        return None
    return bool(getattr(info, capability, True))


def _build_request_kwargs(
    model: str,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    temperature: float | None = None,
    reasoning_effort: str | None = None,
    web_search: bool = False,
    service_tier: str | None = None,
    verbosity: str | None = None,
    session_id: str = "",
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Собрать kwargs для chat.completions.create.

    Sampling-параметры (temperature/top_p/top_k) — per-model через
    MODEL_PROFILES (agent_coder/llm/profiles.py). Для моделей из реестра
    профиль авторитетен: явный `temperature` игнорируется, чтобы не
    перебивать рекомендованные вендором значения (Qwen 0.6, GLM 1.0,
    Nemo 0.35). Пустой профиль = sampling не отправляем (Claude 4.7+,
    GPT-5/6 отклоняют любое не-дефолтное значение).

    `reasoning_effort` отправляется тогда и только тогда, когда каталог
    (`catalog.get(model).reasoning_effort`) явно подтверждает поддержку.
    Значение передаётся как `extra_body.reasoning.effort`.

    Модели из REASONING_NO_NONE_MODELS требуют отдельной обработки `none`.

    Для моделей вне реестра (profile is None) — legacy-поведение:
    явный `temperature` уходит как есть.

    Вынесено отдельно от chat() — чтобы тестировать без mock httpx/OpenAI.
    """
    kwargs: dict[str, Any] = {"model": model, "messages": messages}
    if tools:
        kwargs["tools"] = tools
    if tool_choice:
        from agent_coder.models import NO_FORCED_TOOL_CHOICE_MODELS

        if tool_choice in ("required", "any") and model in NO_FORCED_TOOL_CHOICE_MODELS:
            kwargs["tool_choice"] = "auto"
        else:
            kwargs["tool_choice"] = tool_choice

    profile = get_profile(model)
    if profile is not None:
        # Модель в реестре: sampling-параметры — только из профиля.
        # top_k — не параметр OpenAI SDK (TypeError: unexpected keyword),
        # но RouterAI принимает его через extra_body (probe 2026-11-04).
        from agent_coder.models import NO_SAMPLING_PARAMS_MODELS

        if model not in NO_SAMPLING_PARAMS_MODELS:
            for key in ("temperature", "top_p"):
                if key in profile:
                    kwargs[key] = profile[key]
            if "top_k" in profile:
                kwargs.setdefault("extra_body", {})["top_k"] = profile["top_k"]

        # Пиннинг провайдера (RouterAI extension). `provider` — top-level
        # в JSON-теле, но openai-python не знает такого kwarg, поэтому
        # отправляем через extra_body. setdefault — чтобы не затереть
        # уже положенные туда top_k / reasoning.
        if "provider" in profile:
            kwargs.setdefault("extra_body", {})["provider"] = profile["provider"]
    elif temperature is not None:
        # Модель вне реестра: legacy-поведение.
        kwargs["temperature"] = temperature

    effort = reasoning_effort
    from agent_coder.models import (
        ANTHROPIC_ADAPTIVE_REASONING_MODELS,
        GPT6_NO_NONE_MODELS,
        GPT6_REASONING_MODELS,
        REASONING_NO_NONE_MODELS,
    )

    # Каталог RouterAI не отражает effort на endpoint'ах Claude 5.5 и GPT-6
    # (0/N и 1/N), поэтому доверяем тем же наборам, что и UI
    # (models.reasoning_levels_for), а не только catalog.reasoning_effort.
    supports_effort = (
        _supports(model, "reasoning_effort") is True
        or model in ANTHROPIC_ADAPTIVE_REASONING_MODELS
        or model in GPT6_REASONING_MODELS
    )
    if effort and supports_effort:
        if effort == "none" and (
            model in REASONING_NO_NONE_MODELS or model in GPT6_NO_NONE_MODELS
        ):
            # Claude 5.5 и GPT-6 Sol не принимают "none" (400) — минимальный уровень.
            kwargs.setdefault("extra_body", {})["reasoning"] = {"effort": "low"}
        else:
            kwargs.setdefault("extra_body", {})["reasoning"] = {"effort": effort}

    if web_search:
        if model == "openai/gpt-6-luna":
            kwargs.setdefault("extra_body", {})["provider"] = {
                "order": ["OpenAI"],
                "allow_fallbacks": False,
            }
        # plugins — расширение RouterAI, которого нет в сигнатуре
        # AsyncCompletions.create. В top-level kwargs SDK падает с
        # «unexpected keyword argument 'plugins'» (живой прогон 2026-11-21:
        # сессионный 🌐 Web search не работал вовсе). Провайдерские поля
        # уходят только через extra_body.
        kwargs.setdefault("extra_body", {})["plugins"] = [
            {
                "id": "web",
                "engine": config.WEB_SEARCH_ENGINE,
                "max_results": config.WEB_SEARCH_MAX_RESULTS,
            }
        ]
    if service_tier:
        kwargs["service_tier"] = service_tier
    if verbosity:
        # Явный выбор пользователя передаём даже при неполной endpoint metadata.
        kwargs["verbosity"] = verbosity
    if session_id:
        # Sticky-роутинг RouterAI: один и тот же x-session-id держит запросы
        # сессии на одном upstream. Без него балансировщик может увести
        # следующий запрос на другую машину и убить prefix-кэш (cache_read
        # падает до 0, input дорожает). Заголовок есть в сигнатуре
        # AsyncCompletions.create — см. tests/test_client_kwargs_compat.py.
        kwargs["extra_headers"] = {"x-session-id": session_id}

    # Лимит выхода. None → берём config.MAX_OUTPUT_TOKENS (единый источник);
    # 0 → не отправляем вовсе (доверяем дефолту провайдера).
    # max_tokens, а не max_completion_tokens: по endpoints он поддержан у
    # 5/5, 6/6, 49/49, 20/20, тогда как max_completion_tokens — у 1–2 из N
    # (docs/ROUTERAI_API.md). Живой probe 2026-11-21: все 8 curated-моделей
    # приняли max_tokens без ошибки.
    limit = config.MAX_OUTPUT_TOKENS if max_tokens is None else max_tokens
    if limit and limit > 0:
        # The load balancer may select any model endpoint. Keep a configured
        # output cap within the tightest known provider limit; unknown metadata
        # preserves the configured value.
        try:
            from agent_coder.model_catalog import catalog

            info = catalog.get(model)
        except Exception:  # pragma: no cover — catalog should be importable
            info = None
        endpoint_limit = getattr(info, "max_completion_tokens", 0)
        if not (isinstance(endpoint_limit, int) and endpoint_limit > 0):
            endpoint_limit = getattr(info, "max_output", 0) or getattr(
                info, "max_output_tokens", 0
            )
        if isinstance(endpoint_limit, int) and endpoint_limit > 0:
            limit = min(limit, endpoint_limit)
        kwargs["max_tokens"] = limit
    return kwargs


class LLMClient:
    """Обёртка над AsyncOpenAI, заточенная под RouterAI."""

    def __init__(self) -> None:
        from agent_coder.llm.providers import ProviderClient

        self._providers = ProviderClient()
        self._client: AsyncOpenAI | None = None
        self._http: httpx.AsyncClient | None = None
        # Счётчики для замеров: вызовы chat() и HTTP-попытки (с retry) по источнику.
        self.calls: Counter[str] = Counter()
        self.attempts: Counter[str] = Counter()

    async def start(self) -> None:
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(config.ROUTERAI_TIMEOUT, connect=15.0)
        )
        self._client = AsyncOpenAI(
            api_key=config.ROUTERAI_API_KEY,
            base_url=f"{config.ROUTERAI_BASE_URL.rstrip('/')}/",
            # Retry и учёт HTTP-попыток принадлежат _with_retry, не SDK.
            max_retries=0,
            # openai 3.x использует вендоренный httpx (namespace "httpx2"),
            # mypy не видит совпадения типов с нашим httpx 0.28.
            # На рантайме это один и тот же класс.
            http_client=self._http,  # type: ignore[arg-type]
        )

    async def close(self) -> None:
        if self._http:
            await self._http.aclose()
            self._http = None
        self._client = None

    @property
    def client(self) -> AsyncOpenAI:
        if not self._client:
            raise RuntimeError("LLMClient не запущен. Вызови start().")
        return self._client

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        web_search: bool = False,
        service_tier: str | None = None,
        verbosity: str | None = None,
        session_id: str = "",
        stable_count: int | None = None,
        summary_count: int | None = None,
        max_tokens: int | None = None,
        source: str = "unknown",
        task_id: str = "",
        trigger: str = "unknown",
        context_estimate_tokens: int | None = None,
        compacted_reads: int = 0,
        compacted_results: int = 0,
        compacted_chars_saved: int = 0,
        compacted_tokens_est: int = 0,
    ) -> ChatResponse:
        """Один вызов LLM с retry.

        `source` — откуда вызов (loop/guard/compress) — для счётчиков.

        `reasoning_effort` — none | minimal | low | medium | high | xhigh |
        max | ultra | None. Явный "none" передаётся, чтобы отключить
        профильный baseline на поддерживающих его endpoint'ах. None означает
        использовать baseline профиля, если он задан.

        `max_tokens` — лимит выхода. None → config.MAX_OUTPUT_TOKENS,
        0 → не отправлять.
        """
        from agent_coder.llm.providers import executor_for

        if executor_for(model) != "agent":
            from agent_coder.llm.telemetry import record_attempt, record_call

            self.calls[source] += 1
            self.attempts[source] += 1
            record_call(source)
            record_attempt(source)
            return await self._providers.chat(
                model,
                messages,
                tools=tools,
                max_tokens=max_tokens
                if max_tokens is not None
                else config.MAX_OUTPUT_TOKENS,
                temperature=temperature,
            )

        kwargs = _build_request_kwargs(
            model,
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            web_search=web_search,
            service_tier=service_tier,
            verbosity=verbosity,
            session_id=session_id,
            max_tokens=max_tokens,
        )

        # Кэш провайдера (проверено probe'ами RouterAI 2026-11-20):
        # - Anthropic кэширует только с явным cache_control. Точку ставим в
        #   content последнего СТАБИЛЬНОГО сообщения (_apply_cache_anchor):
        #   top-level cache_control ставит её в КОНЕЦ запроса, а там теперь
        #   волатильный хвост → каждый turn уникален (замер: 27/27 cache=0).
        # - OpenAI (GPT-6/5.x) и DeepSeek кэшируют АВТОМАТИЧЕСКИ, но только
        #   при стабильном ПРЕФИКСЕ запроса. Любой волатильный блок в начале
        #   (system, раньше истории) сбивает кэш на всём контексте — поэтому
        #   system стабилен, а [WORK_STATE]/[ПРОЧИТАННЫЕ ФАЙЛЫ] уходят в хвост.
        # - prompt_cache_key НЕ используем: он партиционирует кэш, и первый
        #   запрос с новым ключом всегда промахивается (контроль: 0 vs 12618).
        #   Стабильность держит x-session-id (см. выше).
        if model.startswith("anthropic/"):
            kwargs["messages"] = _apply_cache_anchor(messages, stable_count)

        from agent_coder.llm.telemetry import current_run

        telemetry = current_run.get()
        run_id = telemetry.run_id if telemetry is not None else "-"
        iteration = telemetry.iterations if telemetry is not None else 0
        request_id = uuid.uuid4().hex[:12]
        context_fingerprint = _system_prompt_fingerprint(messages)
        session_fingerprint = (
            hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
            if session_id
            else "-"
        )
        summary_marker: int | str = summary_count if summary_count is not None else "-"
        context_marker: int | str = (
            context_estimate_tokens if context_estimate_tokens is not None else "-"
        )
        logger.info(
            "LLM → request_id=%s source=%s session_fp=%s task_id=%s run_id=%s trigger=%s iteration=%d model=%s "
            "summary_count=%s system_fp=%s msgs=%d tools=%d reasoning=%s "
            "context_est=%s compacted_reads=%d compacted_results=%d "
            "compacted_chars_saved=%d compacted_tokens_est=%d",
            request_id,
            source,
            session_fingerprint,
            task_id or "-",
            run_id,
            trigger,
            iteration,
            model,
            summary_marker,
            context_fingerprint,
            len(messages),
            len(tools) if tools else 0,
            reasoning_effort or "-",
            context_marker,
            compacted_reads,
            compacted_results,
            compacted_chars_saved,
            compacted_tokens_est,
        )

        from agent_coder.llm.telemetry import record_attempt, record_call

        self.calls[source] += 1
        record_call(source)
        started_at = time.monotonic()
        request_attempts = 0

        async def send():
            nonlocal request_attempts
            request_attempts += 1
            record_attempt(source)
            return await self.client.chat.completions.create(**kwargs)

        try:
            response = await self._with_retry(
                send,
                op_name=f"chat({model})",
                source=source,
            )
        except (Exception, asyncio.CancelledError) as exc:
            logger.warning(
                "LLM failed request_id=%s source=%s session_fp=%s "
                "task_id=%s run_id=%s trigger=%s iteration=%d model=%s attempts=%d duration_ms=%d "
                "error_type=%s",
                request_id,
                source,
                session_fingerprint,
                task_id or "-",
                run_id,
                trigger,
                iteration,
                model,
                request_attempts,
                round((time.monotonic() - started_at) * 1000),
                type(exc).__name__,
            )
            raise
        duration_ms = round((time.monotonic() - started_at) * 1000)

        choices = getattr(response, "choices", None)
        if not choices:
            logger.warning(
                "LLM failed request_id=%s source=%s session_fp=%s "
                "task_id=%s run_id=%s trigger=%s iteration=%d model=%s attempts=%d duration_ms=%d "
                "error_type=missing_choices",
                request_id,
                source,
                session_fingerprint,
                task_id or "-",
                run_id,
                trigger,
                iteration,
                model,
                request_attempts,
                duration_ms,
            )
            extra = getattr(response, "model_extra", None)
            provider_error = None
            if isinstance(extra, dict):
                provider_error = extra.get("error")
            extra_keys = (
                sorted(
                    _safe_log_text(key, 80) for key in extra if isinstance(key, str)
                )[:20]
                if isinstance(extra, dict)
                else []
            )
            logger.warning(
                "LLM returned response without choices: request_model=%s "
                "response_id=%s response_model=%s tier=%s choices_type=%s "
                "usage_type=%s extra_keys=%s",
                _safe_log_text(model),
                _safe_log_text(getattr(response, "id", None)),
                _safe_log_text(getattr(response, "model", None)),
                _safe_log_text(getattr(response, "service_tier", None)),
                type(choices).__name__,
                type(getattr(response, "usage", None)).__name__,
                extra_keys,
            )
            if provider_error is not None:
                logger.warning("LLM provider error payload: %r", provider_error)
            msg = "LLM-провайдер вернул пустой ответ (отсутствует choices)."
            if provider_error is not None:
                msg = f"{msg} Провайдер: {provider_error!r}"
            raise LLMError(msg, retryable=False)

        usage = _extract_usage(response)
        provider = _extract_provider(response)
        # Per-request usage: нужен для замера кэша до/после compress
        # (итоговые суммы в сессии не позволяют разделить эффекты).
        # id нужен для сверки стоимости через GET /generation?id=...
        # service_tier — фактический тариф ответа.
        logger.info(
            "LLM ← request_id=%s source=%s session_fp=%s task_id=%s run_id=%s trigger=%s iteration=%d model=%s "
            "summary_count=%s system_fp=%s id=%s tier=%s in=%d out=%d "
            "finish_reason=%s attempts=%d duration_ms=%d "
            "cache_read=%d cache_write=%d reasoning=%d cost=%.4f provider=%s "
            "context_est=%s compacted_reads=%d compacted_results=%d "
            "compacted_chars_saved=%d compacted_tokens_est=%d",
            request_id,
            source,
            session_fingerprint,
            task_id or "-",
            run_id,
            trigger,
            iteration,
            model,
            summary_marker,
            context_fingerprint,
            getattr(response, "id", None) or "-",
            getattr(response, "service_tier", None) or "-",
            usage.input_tokens,
            usage.output_tokens,
            getattr(choices[0], "finish_reason", None) or "-",
            request_attempts,
            duration_ms,
            usage.cache_read_tokens,
            usage.cache_write_tokens,
            usage.reasoning_tokens,
            usage.cost,
            provider or "-",
            context_marker,
            compacted_reads,
            compacted_results,
            compacted_chars_saved,
            compacted_tokens_est,
        )

        choice = response.choices[0]
        msg = choice.message

        tool_calls: list[ToolCall] = []
        for tc in msg.tool_calls or []:
            argument_error = ""
            try:
                args = (
                    json.loads(tc.function.arguments) if tc.function.arguments else {}
                )
            except json.JSONDecodeError as e:
                logger.warning("Плохой JSON в tool_call %s: %s", tc.function.name, e)
                argument_error = "Некорректный JSON аргументов инструмента"
                args = {"_raw": tc.function.arguments, "_error": argument_error}
            if not isinstance(args, dict):
                logger.warning(
                    "Аргументы tool_call %s не являются объектом", tc.function.name
                )
                argument_error = "Аргументы инструмента должны быть JSON-объектом"
                args = {"_raw": tc.function.arguments, "_error": argument_error}
            tool_calls.append(
                ToolCall(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=args,
                    argument_error=argument_error,
                )
            )

        assistant = AssistantMessage(
            content=strip_dsml(msg.content or ""),
            tool_calls=tool_calls,
            reasoning=_extract_reasoning(msg),
        )
        return ChatResponse(
            message=assistant,
            usage=usage,
            raw=response,
            provider=provider,
            finish_reason=getattr(choice, "finish_reason", None) or "",
        )

    async def _with_retry(self, factory, op_name: str, source: str = "unknown"):
        attempts = max(1, config.MAX_RETRIES)
        backoff = max(1.0, config.RETRY_BACKOFF)
        last: Exception | None = None
        for i in range(attempts):
            self.attempts[source] += 1
            try:
                return await factory()
            except APITimeoutError as e:
                last = e
            except (APIConnectionError, RateLimitError) as e:
                last = e
            except APIError as e:
                status = getattr(e, "status_code", None) or 0
                if status == 402:
                    # Финансовое состояние аккаунта — не retryable, не ротация.
                    raise LLMError(
                        "Недостаточно средств на балансе LLM-провайдера (402). "
                        "Пополните счёт или переключитесь на другую модель.",
                        retryable=False,
                        code=402,
                    ) from e
                if 400 <= status < 500 and status != 429:
                    raise
                last = e

            # Retry-After (если RouterAI его прислал) — приоритетнее
            # экспоненциального backoff.
            retry_after = _parse_retry_after(last)
            if retry_after is not None:
                wait = retry_after
                src = " [Retry-After]"
            else:
                base = backoff**i
                # Jitter: 0..25% сверху, чтобы клиенты не били в одну точку
                wait = base + random.uniform(0, base * 0.25)
                src = ""
            # Потолок: не ждём больше 60 с, даже если сервер просит
            wait = min(wait, 60.0)

            logger.warning(
                "%s: попытка %d/%d провалена (%s), ждём %.2fs%s",
                op_name,
                i + 1,
                attempts,
                type(last).__name__,
                wait,
                src,
            )
            if i < attempts - 1:
                await asyncio.sleep(wait)

        if last is None:
            raise RuntimeError(
                f"{op_name}: retry-цикл завершился без исключения "
                f"(attempts={attempts}, вероятно, ошибка в логике)"
            )
        raise last

    async def get_balance(self) -> dict[str, Any]:
        """Получить баланс/лимиты аккаунта routerai."""
        if not self._http:
            raise RuntimeError("LLMClient не запущен")
        url = f"{config.ROUTERAI_BASE_URL.rstrip('/')}/credits"
        resp = await self._http.get(
            url,
            headers={"Authorization": f"Bearer {config.ROUTERAI_API_KEY}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()


def _parse_retry_after(exc: Exception) -> float | None:
    """Retry-After из HTTP-ответа (секунды или HTTP-дата). None если нет.

    RouterAI/провайдеры могут присылать Retry-After в 429/503. Уважать его
    важнее, чем экспоненциальный backoff.
    """
    resp = getattr(exc, "response", None)
    if resp is None:
        return None
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    # HTTP-date формат: "Wed, 21 Oct 2015 07:28:00 GMT"
    try:
        from datetime import datetime
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(raw)
        if dt is None:
            return None
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


def _extract_reasoning(message: Any) -> str:
    """Текст рассуждений модели (chain-of-thought) из сообщения RouterAI.

    В SDK `ChatCompletionMessage` такого поля нет — RouterAI кладёт его в
    `model_extra["reasoning"]`. Живой probe 2026-11-22 (deepseek-v4.1-flash,
    reasoning_effort=high) вернул именно там: «We need answer one number.
    17*23=391…». Пробуем также `reasoning_content` — так поле называют
    OpenAI-совместимые прокси вроде vLLM.

    Пустая строка, если провайдер рассуждения не отдал: у Claude через
    RouterAI поля нет, и это нормальный режим, а не ошибка.
    """
    extra = getattr(message, "model_extra", None) or {}
    for key in ("reasoning", "reasoning_content"):
        value = extra.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _extract_provider(response: Any) -> str:
    """Фактический провайдер ответа (B7).

    RouterAI кладёт его в ТЕЛО ответа рядом с ``choices``/``usage`` —
    ``"provider":"BytePlus"`` (живой probe 2026-11-22,
    deepseek/deepseek-v4.1-flash). OpenAI-совместимый SDK не знает такого поля
    и может убрать его в ``model_extra``, а у endpoints то же поле называется
    ``provider_name`` — поэтому перебираем все три варианта.

    Пустая строка, если провайдер не отдал (другие прокси): это нормальный
    режим, а не ошибка — тогда цена считается по ``/models``, как раньше.
    """
    names = ("provider", "provider_name")
    for key in names:
        value = getattr(response, key, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = getattr(response, "model_extra", None)
    if isinstance(extra, dict):
        for key in names:
            value = extra.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _extract_usage(response: Any) -> Usage:
    raw = getattr(response, "usage", None)
    if raw is None:
        return Usage()

    def _get(name: str, default: int = 0) -> int:
        value = getattr(raw, name, None)
        return int(value) if isinstance(value, (int, float)) else default

    input_tokens = _get("prompt_tokens") or _get("input_tokens")
    output_tokens = _get("completion_tokens") or _get("output_tokens")
    # Токены рассуждений. Claude через RouterAI отдаёт 0, DeepSeek — реальное
    # число; метрика нужна, чтобы видеть, сколько «съел» reasoning.
    completion_details = getattr(raw, "completion_tokens_details", None)
    reasoning_tokens = (
        int(getattr(completion_details, "reasoning_tokens", 0) or 0)
        if completion_details is not None
        else 0
    )

    details = getattr(raw, "prompt_tokens_details", None)
    cache_read = 0
    cache_write = 0
    if details is not None:
        cache_read = int(getattr(details, "cached_tokens", 0) or 0)
        # B4.x (2026-11-10 probe): RouterAI кладёт cache_write_tokens в тот же
        # prompt_tokens_details — раньше теряли. Cost из raw.cost уже учитывает
        # +25% к prompt для write (probe: RATIO 1.05); поле — для метрики,
        # не для пересчёта cost.
        cache_write = int(getattr(details, "cache_write_tokens", 0) or 0)

    cost: float = 0.0
    direct = getattr(raw, "cost", None)
    if isinstance(direct, (int, float)):
        cost = float(direct)
    if cost == 0.0:
        extra = getattr(raw, "model_extra", None) or {}
        val = extra.get("cost")
        if isinstance(val, (int, float)):
            cost = float(val)
    if cost == 0.0 and hasattr(raw, "model_dump"):
        dumped = raw.model_dump()
        val = dumped.get("cost")
        if isinstance(val, (int, float)):
            cost = float(val)

    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=reasoning_tokens,
        cost=cost,
    )
