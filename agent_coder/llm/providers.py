"""Explicit, manually selected LLM providers. No cross-provider fallback."""

from __future__ import annotations

import asyncio
import json
import math
import os
import ssl
import time
import uuid
from typing import Any

import httpx

from agent_coder.llm.types import (
    AssistantMessage,
    ChatResponse,
    LLMError,
    ToolCall,
    Usage,
)
from agent_coder.models.base import ModelInfo

EXECUTORS = ("agent", "codex", "ollama", "gigachat")
LABELS = {
    "agent": "Agent Coder",
    "codex": "Codex",
    "ollama": "Ollama / Qwen",
    "gigachat": "GigaChat",
}


def executor_for(model: str) -> str:
    for provider in ("ollama", "gigachat"):
        if model.startswith(provider + "/"):
            return provider
    return "agent"


def _context(name: str) -> int:
    try:
        return max(4096, int(os.getenv(name, "32768")))
    except ValueError:
        return 32768


def _price(name: str) -> float:
    try:
        value = float(os.getenv(name, ""))
        return value if math.isfinite(value) and value >= 0 else -1
    except ValueError:
        return -1


def _giga_key() -> str:
    return (
        os.getenv("GIGACHAT_CREDENTIALS")
        or os.getenv("GIGACHAT_AUTH_KEY")
        or os.getenv("GIGACHAT_API_KEY")
        or os.getenv("GIGACHAT_AUTHORIZATION_KEY")
        or ""
    )


def _giga_prices_set() -> bool:
    return all(
        _price(k) >= 0 for k in ("GIGACHAT_INPUT_PRICE", "GIGACHAT_OUTPUT_PRICE")
    )


def gigachat_issue() -> str | None:
    """Why GigaChat requests would fail with this configuration, if they would."""
    issues = []
    if not _giga_key():
        issues.append("нет ключа GIGACHAT_CREDENTIALS или GIGACHAT_API_KEY")
    if not _giga_prices_set():
        issues.append("не заданы тарифы GIGACHAT_INPUT_PRICE и GIGACHAT_OUTPUT_PRICE")
    return "; ".join(issues) or None


def provider_models() -> list[ModelInfo]:
    models = [
        ModelInfo(
            "ollama/qwen3.5:9b",
            "Qwen3.5 9B",
            _context("OLLAMA_QWEN35_CONTEXT"),
            False,
            vision=True,
            max_output_tokens=2048,
        ),
        ModelInfo(
            "ollama/qwen3:8b",
            "Qwen3 8B",
            _context("OLLAMA_QWEN3_CONTEXT"),
            False,
            max_output_tokens=2048,
        ),
    ]
    for name in dict.fromkeys(
        (
            os.getenv("GIGACHAT_MODELS") or os.getenv("GIGACHAT_MODEL") or "GigaChat"
        ).split(",")
    ):
        name = name.strip()
        if name:
            models.append(
                ModelInfo(
                    "gigachat/" + name,
                    name,
                    _context("GIGACHAT_CONTEXT"),
                    False,
                    input_price=max(0, _price("GIGACHAT_INPUT_PRICE")),
                    output_price=max(0, _price("GIGACHAT_OUTPUT_PRICE")),
                    max_output_tokens=2048,
                )
            )
    return models


def default_model(executor: str) -> str | None:
    return next(
        (m.id for m in provider_models() if executor_for(m.id) == executor), None
    )


def _giga_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate persisted OpenAI history to GigaChat v1 single-function calls."""
    result = []
    calls: dict[str, str] = {}
    for msg in messages:
        role = msg["role"]
        content = msg.get("content") or ""
        if isinstance(content, list):
            if any(p.get("type") != "text" for p in content):
                raise LLMError(
                    "GigaChat: вложения в этом адаптере не поддерживаются",
                    retryable=False,
                )
            content = "\n".join(p.get("text", "") for p in content)
        if role == "tool":
            name = calls.get(msg.get("tool_call_id", ""))
            if not name:
                raise LLMError(
                    "GigaChat: отсутствует исходный вызов функции", retryable=False
                )
            try:
                value = json.loads(content)
            except (ValueError, TypeError):
                value = content
            if not isinstance(value, dict):
                value = {"result": value}
            result.append(
                {
                    "role": "function",
                    "name": name,
                    "content": json.dumps(value, ensure_ascii=False),
                }
            )
            continue
        item = {"role": role, "content": content}
        if msg.get("tool_calls"):
            if len(msg["tool_calls"]) != 1:
                raise LLMError(
                    "GigaChat v1: параллельные вызовы не поддерживаются",
                    retryable=False,
                )
            tc = msg["tool_calls"][0]
            fn = tc["function"]
            calls[tc["id"]] = fn["name"]
            item["function_call"] = {
                "name": fn["name"],
                "arguments": json.loads(fn["arguments"]),
            }
            if tc["id"].startswith("giga:"):
                item["functions_state_id"] = tc["id"][5:].split(":", 1)[0]
        result.append(item)
    return result


class ProviderClient:
    """Provider-specific HTTP requests; credentials never sent to another provider."""

    def __init__(self) -> None:
        self.token: str | None = None
        self.expires = 0.0
        self.lock = asyncio.Lock()

    async def _giga_token(self, http: httpx.AsyncClient) -> str:
        async with self.lock:
            if self.token and time.time() < self.expires - 60:
                return self.token
            key = _giga_key()
            if not key:
                raise LLMError(
                    "GigaChat: ключ авторизации не настроен", retryable=False
                )
            key = key.removeprefix("Basic ").strip()
            response = await http.post(
                "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                headers={"Authorization": "Basic " + key, "RqUID": str(uuid.uuid4())},
                data={"scope": os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")},
            )
            response.raise_for_status()
            data = response.json()
            token: str = data["access_token"]
            self.token = token
            expiry = float(data["expires_at"])
            self.expires = expiry / 1000 if expiry > 1e12 else expiry
            return token

    async def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> ChatResponse:
        provider = executor_for(model)
        info = next((m for m in provider_models() if m.id == model), None)
        if not info:
            raise LLMError("Неизвестная модель нового исполнителя", retryable=False)
        if provider == "gigachat" and not _giga_prices_set():
            raise LLMError(
                "GigaChat: задайте тарифы GIGACHAT_INPUT_PRICE и GIGACHAT_OUTPUT_PRICE (0 для предоплаченного пакета)",
                retryable=False,
            )
        limit = min(max_tokens or info.max_output_tokens, info.max_output_tokens)
        body: dict[str, Any] = {
            "model": model.split("/", 1)[1],
            "messages": messages,
            "stream": False,
            "max_tokens": limit,
            "temperature": temperature if temperature is not None else 0.1,
        }
        try:
            verify = (
                ssl.create_default_context(cafile=os.environ["GIGACHAT_CA_BUNDLE"])
                if provider == "gigachat" and os.getenv("GIGACHAT_CA_BUNDLE")
                else True
            )
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(180, connect=10), verify=verify, trust_env=False
            ) as http:
                if provider == "ollama":
                    url = (
                        os.getenv(
                            "OLLAMA_BASE_URL", "http://127.0.0.1:11435/v1"
                        ).rstrip("/")
                        + "/chat/completions"
                    )
                    body["reasoning_effort"] = "none"
                    if tools:
                        body["tools"] = tools
                    headers = {"Authorization": "Bearer ollama"}
                else:
                    url = "https://api.giga.chat/v1/chat/completions"
                    body["messages"] = _giga_messages(messages)
                    body["function_call"] = "auto" if tools else "none"
                    if tools:
                        body["functions"] = [
                            t["function"] for t in tools if t.get("type") == "function"
                        ]
                    headers = {
                        "Authorization": "Bearer " + await self._giga_token(http)
                    }
                response = await http.post(url, json=body, headers=headers)
                if provider == "gigachat" and response.status_code == 401:
                    self.expires = 0
                response.raise_for_status()
                data = response.json()
            choice = data["choices"][0]
            msg = choice["message"]
            calls = []
            raw_calls = msg.get("tool_calls") or []
            if provider == "gigachat" and msg.get("function_call"):
                state = msg.get("functions_state_id")
                if not state:
                    raise LLMError(
                        "GigaChat: отсутствует functions_state_id", retryable=False
                    )
                raw_calls = [
                    {
                        "id": f"giga:{state}:{uuid.uuid4().hex}",
                        "function": msg["function_call"],
                    }
                ]
            for tc in raw_calls:
                fn = tc["function"]
                args = fn.get("arguments", {})
                try:
                    args = json.loads(args) if isinstance(args, str) else args
                    if not isinstance(args, dict):
                        raise ValueError("arguments")
                except (ValueError, TypeError):
                    calls.append(
                        ToolCall(tc["id"], fn["name"], {}, "Некорректные аргументы")
                    )
                else:
                    calls.append(ToolCall(tc["id"], fn["name"], args))
            u = data.get("usage") or {}
            inp, out = (
                int(u.get("prompt_tokens", 0)),
                int(u.get("completion_tokens", 0)),
            )
            usage = Usage(
                input_tokens=inp,
                output_tokens=out,
                cache_read_tokens=int(
                    (u.get("prompt_tokens_details") or {}).get(
                        "cached_tokens", u.get("precached_prompt_tokens", 0)
                    )
                ),
                cost=(inp * info.input_price + out * info.output_price) / 1e6,
            )
            finish = choice.get("finish_reason", "")
            if finish == "function_call":
                finish = "tool_calls"
            from agent_coder.log_safety import strip_dsml

            return ChatResponse(
                AssistantMessage(strip_dsml(msg.get("content") or ""), calls),
                usage,
                provider=provider,
                finish_reason=finish,
            )
        except LLMError:
            raise
        except httpx.HTTPStatusError as exc:
            raise LLMError(
                f"{LABELS[provider]}: HTTP {exc.response.status_code}",
                retryable=False,
                code=exc.response.status_code,
            ) from None
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            OSError,
            AttributeError,
        ):
            raise LLMError(
                f"{LABELS[provider]}: недоступен или некорректный ответ",
                retryable=False,
            ) from None
