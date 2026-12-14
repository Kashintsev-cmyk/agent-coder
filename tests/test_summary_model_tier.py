"""Суммаризация ограничена моделями с ценовым тиром."""

from agent_coder.agent.compression import _summary_model_for


def test_only_haiku_and_luna_summarize_themselves():
    assert _summary_model_for("anthropic/claude-haiku-5.5") == (
        "anthropic/claude-haiku-5.5"
    )
    assert _summary_model_for("openai/gpt-6-luna") == "openai/gpt-6-luna"


def test_sol_uses_luna_for_summary():
    assert _summary_model_for("openai/gpt-6.2-sol") == "openai/gpt-6-luna"


def test_other_models_do_not_summarize():
    for model_id in (
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
        "anthropic/claude-fable-5.2",
        "deepseek/deepseek-v4.1-flash-1017",
        "google/gemini-4-neon",
        "google/gemini-4-hydrogen",
    ):
        assert _summary_model_for(model_id) is None
