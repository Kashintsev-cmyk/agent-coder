"""Per-message выбор reasoning: уровни и условие показа."""

from agent_coder.models import reasoning_levels_for
from agent_coder.telegram.handlers.pre_run import _is_complex


def test_claude_no_none():
    assert "none" not in reasoning_levels_for("anthropic/claude-opus-5.5", True)


def test_deepseek_has_none():
    assert "none" in reasoning_levels_for("deepseek/deepseek-v4.1-flash-1017", True)


def test_gpt6_sol_no_none():
    assert "none" not in reasoning_levels_for("openai/gpt-6.2-sol", True)


def test_short_simple_task_no_choice():
    assert not _is_complex("поправь опечатку в README")


def test_short_complex_marker_shows_choice():
    assert _is_complex("перепиши архитектуру кэша")


def test_long_task_shows_choice():
    assert _is_complex("x" * 250)
