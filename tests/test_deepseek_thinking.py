import pytest

from agent_coder.llm.client import _build_request_kwargs

MESSAGES = [{"role": "user", "content": "test"}]
DEEPSEEK_MODELS = (
    "deepseek/deepseek-v4.1-flash-1017",
    "deepseek/deepseek-v4-pro-0813",
)


@pytest.mark.parametrize("model", DEEPSEEK_MODELS)
@pytest.mark.parametrize("effort", ("none", "low", "high", "max"))
def test_deepseek_reasoning_effort_is_sent(model, effort):
    kwargs = _build_request_kwargs(model, MESSAGES, reasoning_effort=effort)

    assert kwargs["extra_body"]["reasoning"] == {"effort": effort}
    assert "thinking" not in kwargs.get("extra_body", {})


@pytest.mark.parametrize("model", DEEPSEEK_MODELS)
def test_deepseek_without_effort_uses_provider_default(model):
    kwargs = _build_request_kwargs(model, MESSAGES)

    assert "reasoning" not in kwargs.get("extra_body", {})
    assert "thinking" not in kwargs.get("extra_body", {})


def test_effort_not_sent_when_catalog_does_not_support_it(monkeypatch):
    from agent_coder.llm import client

    monkeypatch.setattr(client, "_supports", lambda model, capability: False)
    kwargs = _build_request_kwargs(
        "deepseek/deepseek-v4.1-flash-1017",
        MESSAGES,
        reasoning_effort="high",
    )

    assert "reasoning" not in kwargs.get("extra_body", {})
