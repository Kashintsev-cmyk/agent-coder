"""Страж: docs/REASONING.md соответствует agent_coder/models/.

Если меняешь наборы уровней/дефолты — перегенерируй docs/REASONING.md
(команда в шапке файла) и обнови тест.
"""

from pathlib import Path

from agent_coder import models as M

DOC = Path(__file__).resolve().parents[1] / "docs" / "REASONING.md"

MODELS = [
    "deepseek/deepseek-v4.1-flash-1017",
    "deepseek/deepseek-v4.1-flash-1017",
    "openai/gpt-6-luna",
    "openai/gpt-6-luna",
    "openai/gpt-6.2-sol",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
]


def test_doc_exists():
    assert DOC.exists(), "docs/REASONING.md отсутствует — сгенерируй его"


def test_doc_levels_match_code():
    text = DOC.read_text(encoding="utf-8")
    for m in MODELS:
        levels = M.reasoning_levels_for(m, True)
        default = M.default_reasoning_for(m)
        assert f"`{m}`" in text, f"{m} нет в docs/REASONING.md"
        assert f"`{default}`" in text, f"дефолт {default} для {m} не отражён"
        for lvl in levels:
            assert f"`{lvl}`" in text or lvl in text, (
                f"уровень {lvl} для {m} не отражён"
            )
