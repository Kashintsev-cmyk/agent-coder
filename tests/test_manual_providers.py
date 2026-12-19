import json
import time

import httpx
import pytest

from agent_coder.llm import providers
from agent_coder.llm.types import LLMError


@pytest.fixture
def mock_http(monkeypatch):
    original = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(
            providers.httpx,
            "AsyncClient",
            lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
        )

    return install


@pytest.mark.asyncio
async def test_ollama_native_tool_call(mock_http):
    def handle(request):
        assert str(request.url) == "http://127.0.0.1:11435/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == "none"
        assert payload["model"] == "qwen3.5:9b"
        assert "tools" in payload and "provider" not in payload
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path":"a.py"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    mock_http(handle)
    result = await providers.ProviderClient().chat(
        "ollama/qwen3.5:9b",
        [{"role": "user", "content": "Read a.py"}],
        tools=[{"type": "function", "function": {"name": "read_file"}}],
    )
    assert result.message.tool_calls[0].arguments == {"path": "a.py"}
    assert result.usage.cost == 0
    assert result.provider == "ollama"


@pytest.mark.asyncio
async def test_ollama_outage_no_fallback(mock_http):
    requests = []

    def handle(request):
        requests.append(str(request.url))
        raise httpx.ConnectError("offline")

    mock_http(handle)
    with pytest.raises(LLMError, match="недоступен"):
        await providers.ProviderClient().chat("ollama/qwen3:8b", [])
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_gigachat_oauth_and_tool_roundtrip(mock_http, monkeypatch):
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "fake-key")
    monkeypatch.setenv("GIGACHAT_INPUT_PRICE", "100")
    monkeypatch.setenv("GIGACHAT_OUTPUT_PRICE", "200")
    requests = []

    def handle(request):
        requests.append(str(request.url))
        if "oauth" in str(request.url):
            assert request.headers["Authorization"] == "Basic fake-key"
            return httpx.Response(
                200,
                json={"access_token": "fake-token", "expires_at": time.time() + 1800},
            )
        assert request.headers["Authorization"] == "Bearer fake-token"
        body = json.loads(request.content)
        assert "functions" in body and "tools" not in body
        if len(requests) == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "functions_state_id": "state-1",
                                "function_call": {
                                    "name": "read_file",
                                    "arguments": {"path": "a.py"},
                                },
                            },
                            "finish_reason": "function_call",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        assert body["messages"][1]["functions_state_id"] == "state-1"
        assert body["messages"][2]["role"] == "function"
        assert body["messages"][2]["name"] == "read_file"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]
            },
        )

    mock_http(handle)
    client = providers.ProviderClient()
    messages = [{"role": "user", "content": "Read a.py"}]
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    result = await client.chat("gigachat/GigaChat", messages, tools=tools)
    assert result.usage.cost == pytest.approx(0.002)
    call = result.message.tool_calls[0]
    messages += [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": call.id, "content": "file content"},
    ]
    result = await client.chat("gigachat/GigaChat", messages, tools=tools)
    assert result.message.content == "done"
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_llm_client_dispatch_does_not_use_routerai(mock_http):
    from agent_coder.llm.client import LLMClient

    def handle(request):
        assert request.url.host == "127.0.0.1"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ready"}, "finish_reason": "stop"}]
            },
        )

    mock_http(handle)
    client = LLMClient()
    result = await client.chat(
        [{"role": "user", "content": "test"}], model="ollama/qwen3:8b"
    )
    assert result.message.content == "ready"
    assert client.calls["unknown"] == 1


@pytest.mark.asyncio
async def test_gigachat_requires_explicit_cost_settings(monkeypatch):
    monkeypatch.delenv("GIGACHAT_INPUT_PRICE", raising=False)
    monkeypatch.delenv("GIGACHAT_OUTPUT_PRICE", raising=False)
    with pytest.raises(LLMError, match="тарифы"):
        await providers.ProviderClient().chat("gigachat/GigaChat", [])
