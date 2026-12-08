from agent_coder.llm.client import _build_request_kwargs


MODEL = "deepseek/deepseek-v4.1-flash-1017"
MESSAGES = [{"role": "user", "content": "test"}]


def test_deepseek_thinking_enabled_does_not_send_reasoning_effort():
    kwargs = _build_request_kwargs(
        MODEL,
        MESSAGES,
        reasoning_effort="high",
        deepseek_thinking=True,
    )

    extra = kwargs["extra_body"]
    assert extra["thinking"] == {"type": "enabled"}
    assert "reasoning" not in extra


def test_deepseek_thinking_disabled_does_not_send_reasoning_effort():
    kwargs = _build_request_kwargs(
        MODEL,
        MESSAGES,
        reasoning_effort="high",
        deepseek_thinking=False,
    )

    extra = kwargs["extra_body"]
    assert extra["thinking"] == {"type": "disabled"}
    assert "reasoning" not in extra


def test_unset_deepseek_thinking_is_not_sent():
    kwargs = _build_request_kwargs(MODEL, MESSAGES)

    assert "thinking" not in kwargs.get("extra_body", {})
    assert "reasoning" not in kwargs.get("extra_body", {})


def test_other_models_keep_reasoning_effort_without_thinking():
    kwargs = _build_request_kwargs(
        "deepseek/deepseek-v4.1-flash",
        MESSAGES,
        reasoning_effort="high",
        deepseek_thinking=True,
    )

    extra = kwargs["extra_body"]
    assert extra["reasoning"] == {"effort": "high"}
    assert "thinking" not in extra
