"""Страж: docs/LOOP.md соответствует коду (константы, поля, проверки).

Если меняешь логику итераций/прогресса/автопродолжения — обнови
docs/LOOP.md и этот тест.
"""

from __future__ import annotations

from pathlib import Path

from agent_coder.agent.loop import LoopResult
from agent_coder.config import config

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "LOOP.md"
TASK = ROOT / "agent_coder" / "telegram" / "handlers" / "task.py"


def test_doc_exists():
    assert DOC.exists(), "docs/LOOP.md отсутствует"


def test_loop_result_fields():
    fields = LoopResult.__dataclass_fields__
    assert "new_files_read" in fields, "LoopResult без new_files_read"
    assert "limit_reached" in fields, "LoopResult без limit_reached"
    assert "files_changed" in fields, "LoopResult без files_changed"


def test_config_has_max_auto_continue():
    assert config.MAX_AUTO_CONTINUE >= 1, (
        f"MAX_AUTO_CONTINUE={config.MAX_AUTO_CONTINUE}; "
        "проверь .env и config.py (должно быть >= 1)"
    )


def test_task_uses_new_files_read_in_progress():
    src = TASK.read_text(encoding="utf-8")
    assert "new_files_read" in src, "task.py не учитывает new_files_read в has_progress"


def test_doc_mentions_key_invariants():
    text = DOC.read_text(encoding="utf-8")
    for token in (
        "MAX_ITERATIONS",
        "MAX_AUTO_CONTINUE",
        "new_files_read",
        "limit_reached",
        "estimate_tokens",
        "last_input_tokens",
        "soft_limit",
        "tier_threshold",
    ):
        assert token in text, f"docs/LOOP.md не упоминает {token}"
