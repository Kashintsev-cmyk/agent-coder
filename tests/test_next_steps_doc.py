"""Страж: docs/NEXT_STEPS.md существует и содержит приоритеты P0–P3."""

from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "docs" / "NEXT_STEPS.md"


def test_doc_exists():
    assert DOC.exists(), "docs/NEXT_STEPS.md отсутствует"


def test_priorities_present():
    text = DOC.read_text(encoding="utf-8")
    for prio in ("P0", "P1", "P2", "P3"):
        assert prio in text, f"в NEXT_STEPS нет {prio}"


def test_key_topics_present():
    text = DOC.read_text(encoding="utf-8")
    for topic in (
        "run_command",
        "прогресс",
        "стоимость",
        "vision",
        "мультиагент",
    ):
        assert topic.lower() in text.lower(), f"в NEXT_STEPS нет темы {topic!r}"
