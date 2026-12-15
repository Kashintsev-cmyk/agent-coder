"""Страж: каждый зарегистрированный инструмент описан в docs/TOOLS.md.

Если добавляешь/переименовываешь инструмент — обнови docs/TOOLS.md
и (при изменении лимитов) константы в модуле.
"""

from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "docs" / "TOOLS.md"


def _registered_tools() -> list[str]:
    """Имена всех инструментов из build_registry() (без привязки к режиму)."""
    from agent_coder.tools import build_registry

    return sorted(t.name for t in build_registry().all())


def test_doc_exists():
    assert DOC.exists(), "docs/TOOLS.md отсутствует"


def test_every_tool_documented():
    text = DOC.read_text(encoding="utf-8")
    for name in _registered_tools():
        assert f"`{name}`" in text, f"инструмент {name!r} не описан в docs/TOOLS.md"


def test_doc_mentions_key_limits():
    text = DOC.read_text(encoding="utf-8")
    for token in (
        "READ_MAX_BYTES",
        "READ_MAX_LINES",
        "MAX_BATCH_FILES",
        "MAX_TOTAL_BYTES",
        "MAX_MATCHES",
        "MAX_DIFF_LINES",
    ):
        assert token in text, f"лимит {token} не упомянут в docs/TOOLS.md"


def test_ast_arguments_documented():
    for line in DOC.read_text().splitlines():
        if line.startswith(("| `read_file`", "| `read_files`")):
            assert "symbol" in line and "outline" in line
