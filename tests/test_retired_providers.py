"""Retired providers must never fall back to RouterAI."""

import pytest

from agent_coder.llm.client import LLMClient
from agent_coder.llm.routing import executor_for
from agent_coder.llm.types import LLMError


@pytest.mark.parametrize(
    "model",
    [
        "ollama/qwen3:8b",
        "gigachat/GigaChat",
    ],
)
def test_retired_model_is_not_routerai(model):
    assert executor_for(model) != "agent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "ollama/qwen3:8b",
        "gigachat/GigaChat",
    ],
)
async def test_retired_model_rejected_before_network(model):
    client = LLMClient()

    with pytest.raises(LLMError, match="больше не поддерживается"):
        await client.chat(
            [{"role": "user", "content": "test"}],
            model=model,
        )

    assert not client.calls
    assert not client.attempts
