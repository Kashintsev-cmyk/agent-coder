"""Суммаризатор не должен попадать в tier-множитель (×2/×5)."""

from agent_coder.agent.compression import _summary_model_for


def test_claude_150k_avoids_x5():
    # Haiku tier=100K, вход 150K → deepseek-flash (tier=0)
    assert _summary_model_for("anthropic/claude-sonnet-5.5", 150_000) == (
        "deepseek/deepseek-v4.1-flash-1017"
    )
    assert _summary_model_for("anthropic/claude-opus-5.5", 150_000) == (
        "deepseek/deepseek-v4.1-flash-1017"
    )


def test_deepseek_300k_avoids_luna_x2():
    # Luna tier=272K, вход 300K → deepseek-flash (tier=0)
    assert _summary_model_for("deepseek/deepseek-v4.1-flash-1017", 300_000) == (
        "deepseek/deepseek-v4.1-flash-1017"
    )
    assert _summary_model_for("deepseek/deepseek-v4-pro-0813", 300_000) == (
        "deepseek/deepseek-v4.1-flash-1017"
    )


def test_small_inputs_keep_cheap_models():
    # Малые входы — штатные дешёвые модели, без переключения
    assert _summary_model_for("anthropic/claude-sonnet-5.5", 50_000) == (
        "anthropic/claude-haiku-5.5"
    )
    assert _summary_model_for("openai/gpt-6.1-terra", 200_000) == "openai/gpt-6-luna"


def test_summary_model_env_override(monkeypatch):
    """SUMMARY_MODEL принудительно задаёт суммаризатор."""
    from agent_coder.agent import compression

    monkeypatch.setenv("SUMMARY_MODEL", "qwen/qwen3.8-omni-flash")
    # Даже при большом входе — forced имеет приоритет.
    assert (
        compression._summary_model_for("deepseek/deepseek-v4.1-flash-1017", 500_000)
        == "qwen/qwen3.8-omni-flash"
    )
