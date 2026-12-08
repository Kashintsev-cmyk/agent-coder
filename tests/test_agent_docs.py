"""Страж: документация агента живёт в docs/ и не перечисляется хардкодом.

Правило «не хардкодить список» проверяем так: в project_standard.md и
prompts.py не должно быть фиксированного перечня имён документов —
только ссылка на каталог.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
RULE = ROOT / "agent_coder" / "rules" / "project_standard.md"
PROMPTS = ROOT / "agent_coder" / "agent" / "prompts.py"


def test_docs_dir_exists():
    assert DOCS.is_dir(), "docs/ отсутствует — документация агента должна жить там"


def test_docs_not_empty():
    md = sorted(p.name for p in DOCS.glob("*.md"))
    assert md, "docs/ пуст — нет ни одного *.md"


def test_no_hardcoded_doc_list_in_rule():
    text = RULE.read_text(encoding="utf-8")
    # Ищем фиксированные перечисления вида {REASONING,COMMANDS,TOOLS}
    # или "REASONING.md, COMMANDS.md, TOOLS.md" в одной строке.
    import re

    hard = re.findall(r"\{[A-Z][A-Z_, ]+\}|(?:[A-Z]+\.md[,\s]+){2,}[A-Z]+\.md", text)
    assert not hard, f"в project_standard.md хардкод списка документов: {hard}"


def test_no_hardcoded_doc_list_in_prompts():
    text = PROMPTS.read_text(encoding="utf-8")
    import re

    hard = re.findall(r"(?:[A-Z]+\.md[,\s]+){2,}[A-Z]+\.md", text)
    assert not hard, f"в prompts.py хардкод списка документов: {hard}"


def test_system_prompt_size():
    """Порог напоминает: детали — в docs/, в промпте — указатель.

    Превышение — не баг, а сигнал вынести новый раздел в docs/
    и оставить в промпте одну строку-ссылку.
    """
    from agent_coder.agent.prompts import Mode, system_prompt

    p = system_prompt(Mode.PLAN, workspace="/tmp/example")
    assert len(p) <= 20_000, (
        f"system prompt {len(p)} символов (>20000): "
        "вынеси детали в docs/ и оставь указатель"
    )
