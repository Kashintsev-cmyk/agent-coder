"""Сквозные тесты: AGENTS.md попадает в system_prompt для PLAN/ACT."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_coder.agent import workspace_rules
from agent_coder.agent.prompts import (
    SYSTEM_ACT,
    SYSTEM_PLAN,
    Mode,
    system_prompt,
)
from agent_coder.agent.workspace_rules import (
    MAX_AGENTS_MD_BYTES,
    SECTION_FOOTER,
    SECTION_HEADER,
    TRUNCATION_MARKER,
    clear_cache,
)
from agent_coder.rules import append_command_style


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_cache()
    yield
    clear_cache()


def _write(tmp_path: Path, text: str) -> None:
    (tmp_path / "AGENTS.md").write_text(text, encoding="utf-8")


# (а) есть AGENTS.md — содержимое в промте PLAN, ACT
@pytest.mark.parametrize("mode", [Mode.PLAN, Mode.ACT])
def test_agents_md_added_to_prompt(tmp_path: Path, mode: Mode) -> None:
    _write(tmp_path, "use ruff and pytest")
    out = system_prompt(mode, str(tmp_path))
    assert "use ruff and pytest" in out
    assert SECTION_HEADER.strip() in out
    assert SECTION_FOOTER.strip() in out


# (б) нет файла — промт как раньше, байт-в-байт
@pytest.mark.parametrize(
    "mode,template",
    [
        (Mode.PLAN, SYSTEM_PLAN),
        (Mode.ACT, SYSTEM_ACT),
    ],
)
def test_no_rules_backward_compat(
    tmp_path: Path,
    mode: Mode,
    template: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без AGENTS.md и builtin project standard всё равно есть command style."""
    from agent_coder.agent.prompts import _WORK_STATE_RULE
    from agent_coder.rules import append_command_style

    monkeypatch.setattr(workspace_rules, "append_builtin_standard", lambda p: p)
    ws = str(tmp_path)
    expected = template.format(workspace=ws)
    expected = expected + "\n\n" + _WORK_STATE_RULE
    expected = append_command_style(expected)
    assert system_prompt(mode, ws) == expected


def test_builtin_standard_present_when_no_agents_md(tmp_path: Path) -> None:
    ws = str(tmp_path)
    out = system_prompt(Mode.PLAN, ws)
    assert "--- PROJECT STANDARD (builtin) ---" in out
    assert "Стандарт Python-проектов agent-coder" in out


def test_builtin_standard_and_agents_md_are_both_present(tmp_path: Path) -> None:
    _write(tmp_path, "project-specific rule")
    ws = str(tmp_path)
    out = system_prompt(Mode.PLAN, ws)
    assert "--- PROJECT STANDARD (builtin) ---" in out
    assert "project-specific rule" in out
    assert out.index("project-specific rule") < out.index(
        "--- PROJECT STANDARD (builtin) ---"
    )
    assert "--- COMMAND STYLE (builtin) ---" in out
    assert "собери минимально необходимый контекст" in out


# (в) файл больше лимита — обрезан + маркер, сквозь промт
def test_truncated_through_prompt(tmp_path: Path) -> None:
    _write(tmp_path, "a" * (MAX_AGENTS_MD_BYTES + 1))
    ws = str(tmp_path)
    base = SYSTEM_PLAN.format(workspace=ws)
    out = system_prompt(Mode.PLAN, ws)
    assert TRUNCATION_MARKER.strip() in out
    assert SECTION_HEADER.strip() in out
    assert SECTION_FOOTER.strip() in out
    assert "a" * MAX_AGENTS_MD_BYTES in out
    assert "a" * (MAX_AGENTS_MD_BYTES + 1) not in out
    from agent_coder.agent.prompts import _WORK_STATE_RULE

    upper = (
        len(base.encode("utf-8"))
        + len(SECTION_HEADER.encode("utf-8"))
        + MAX_AGENTS_MD_BYTES
        + len(TRUNCATION_MARKER)
        + 6  # префиксы цитаты: строка данных, пустая строка, маркер
        + len(SECTION_FOOTER)
        + len(("\n\n" + _WORK_STATE_RULE).encode("utf-8"))
        + len("\n\n--- COMMAND STYLE (builtin) ---\n\n")
        + len("\n--- end COMMAND STYLE ---\n")
        + len(
            (Path(__file__).parents[1] / "agent_coder/rules/command_style.md")
            .read_text(encoding="utf-8")
            .rstrip()
            .encode("utf-8")
        )
    )
    from agent_coder.agent.workspace_rules import BUILTIN_FOOTER, BUILTIN_HEADER

    standard_path = Path(__file__).parents[1] / "agent_coder/rules/project_standard.md"
    upper += len(BUILTIN_HEADER) + len(BUILTIN_FOOTER)
    upper += len(standard_path.read_text(encoding="utf-8").rstrip().encode("utf-8"))
    assert len(out.encode("utf-8")) <= upper


# AUDIT получает проектный контекст и общий командный стандарт.


# (д) падение workspace_rules -> откат на base, для PLAN/ACT
@pytest.mark.parametrize(
    "mode,template",
    [
        (Mode.PLAN, SYSTEM_PLAN),
        (Mode.ACT, SYSTEM_ACT),
    ],
)
def test_failure_falls_back_to_base(
    tmp_path: Path,
    mode: Mode,
    template: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "x")

    def boom(*_a: object, **_kw: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(workspace_rules, "append_agents_md", boom)
    ws = str(tmp_path)
    out = system_prompt(mode, ws)
    from agent_coder.agent.prompts import _WORK_STATE_RULE

    expected = template.format(workspace=ws)
    expected = expected + "\n\n" + _WORK_STATE_RULE
    expected = append_command_style(expected)
    assert out == expected


@pytest.mark.parametrize("mode", [Mode.PLAN, Mode.ACT])
def test_command_style_policy_is_appended_after_agents_md(
    tmp_path: Path, mode: Mode
) -> None:
    from agent_coder.rules import load_command_style_standard

    conflict = "Проектное правило с конфликтующим общим указанием."
    _write(tmp_path, conflict)
    out = system_prompt(mode, str(tmp_path))

    assert conflict in out
    assert out.index(conflict) < out.rindex("# Единый командный стиль")
    assert out.rstrip().endswith("--- end COMMAND STYLE ---")
    assert "check_project_standard" in load_command_style_standard()


def test_work_state_rule_is_shared_across_modes() -> None:
    """Единое правило structured memory инжектится в PLAN/ACT/AUDIT."""
    from agent_coder.agent.prompts import _WORK_STATE_RULE

    assert "update_work_state" in _WORK_STATE_RULE
    assert "Объединяй факты" in _WORK_STATE_RULE
    assert "Не вызывай `update_work_state` повторно" in _WORK_STATE_RULE
    for mode in (Mode.PLAN, Mode.ACT, Mode.PLAN):
        assert "update_work_state" in system_prompt(mode, "/tmp")


def test_plan_work_state_rule_is_for_substantial_unfinished_plans() -> None:
    from agent_coder.agent.prompts import _WORK_STATE_RULE

    assert (
        "Короткие исследовательские запросы не требуют записи `todo`"
        in _WORK_STATE_RULE
    )
    assert "существенного плана" not in SYSTEM_PLAN
    assert "незавершённой многошаговой задачи" in _WORK_STATE_RULE
    assert "Не записывай каждый промежуточный вывод" in _WORK_STATE_RULE


def test_prompt_uses_adaptive_workflow_and_preserves_dialogue(tmp_path: Path) -> None:
    out = " ".join(system_prompt(Mode.PLAN, str(tmp_path)).split())
    assert "Если файл и фрагмент известны, читай их напрямую" in out
    assert "его расположение неизвестно" in out
    assert "Не останавливайся между шагами согласованной задачи" in out
    assert "предложи варианты с последствиями и дождись решения" in out
    assert "При смежной проблеме зафиксируй её и обсуди" in out
    assert "не завершая ход только ради промежуточного отчёта" in out
    assert "Группируй независимые безопасные поиски и чтения" in out
    assert "Зависимые действия выполняй последовательно" in out
    assert "Для короткой задачи, завершающейся в текущем ходе" in out
    assert "важные результаты по мере готовности" in out
    assert "не пытаясь сделать всё за один прогон" not in out


def test_plan_response_format_matches_user_request(tmp_path: Path) -> None:
    text = system_prompt(Mode.PLAN, str(tmp_path))
    assert "исследование и аудит завершаются выводами со ссылками на код" in text
    assert "Подробный план нужен только по запросу" in text
    assert "В конце выдай пронумерованный план" not in text


def test_legacy_system_act_alias_matches_plan() -> None:
    from agent_coder.agent.prompts import SYSTEM_ACT

    assert SYSTEM_ACT == SYSTEM_PLAN


def test_agents_md_fits_prompt_limit_without_truncation(tmp_path: Path) -> None:
    content = "project-specific rules" * 10
    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text(content, encoding="utf-8")
    assert len(content.encode("utf-8")) <= MAX_AGENTS_MD_BYTES

    out = system_prompt(Mode.ACT, str(tmp_path))
    assert TRUNCATION_MARKER.strip() not in out
    assert content in out


def test_workspace_command_rules_are_canonical() -> None:
    command_style = (
        Path(__file__).parents[1] / "agent_coder/rules/command_style.md"
    ).read_text(encoding="utf-8")
    assert "собери минимально необходимый контекст" in command_style
    assert "сохраняй и проверяй её exit code отдельно" in command_style
    assert "Не теряй ошибки за pipe" in command_style
    assert "Сначала сохрани статус команды" in command_style
    assert "Не объединяй команды для обхода разрешений" in command_style


def test_command_style_defines_adaptive_project_research() -> None:
    command_style = " ".join(
        (Path(__file__).parents[1] / "agent_coder/rules/command_style.md")
        .read_text(encoding="utf-8")
        .split()
    )
    assert "независимо от наличия" in command_style
    assert "Если пользователь указал конкретный файл" in command_style
    assert "не делай полный обзор репозитория" in command_style
    assert "Если scope неясен" in command_style
    assert "Не выводи полное дерево" in command_style
    assert "Читай их выборочно" in command_style
    assert "изучай только относящиеся к задаче участки" in command_style
    assert "Группируй независимые безопасные поиски и чтения" in command_style
    assert "После изменений выбери проверки по scope" in command_style
    assert "Не требуй читать все Markdown-файлы" in command_style


def test_command_style_uses_scoped_checks_and_explicit_publication() -> None:
    command_style = " ".join(
        (Path(__file__).parents[1] / "agent_coder/rules/command_style.md")
        .read_text(encoding="utf-8")
        .split()
    )
    assert "Не запускай полный CI" in command_style
    assert "не создавай промежуточные коммиты" in command_style
    assert "не публикуй изменения после каждой подзадачи" in command_style
    assert "Проверь итоговый diff" in command_style
    assert "Целевые проверки запускай по scope" in command_style
    assert "повторяй их, только если затронутый код изменился" in command_style
    assert "Полный CI запускай один раз перед публикацией" in command_style
    assert "gate из CI workflow проекта" in command_style
    assert "Публикация — отдельный шаг" in command_style
    assert "не публикуй изменения" in command_style
    assert "Не объединяй независимые изменения" in command_style


@pytest.mark.parametrize("mode", [Mode.PLAN, Mode.ACT, Mode.PLAN])
def test_builtin_command_style_is_available_without_agents_md(
    tmp_path: Path, mode: Mode
) -> None:
    assert not (tmp_path / "AGENTS.md").exists()
    out = system_prompt(mode, str(tmp_path))
    assert "--- COMMAND STYLE (builtin) ---" in out
    assert "Если пользователь указал конкретный файл" in out


def test_unified_prompt_references_builtin_command_rules(tmp_path: Path) -> None:
    out = system_prompt(Mode.PLAN, str(tmp_path))
    assert "--- COMMAND STYLE (builtin) ---" in out


def test_unified_prompt_keeps_edit_safety() -> None:
    assert "Перед правкой читай целевой файл" in SYSTEM_PLAN
    assert "`edit_file`" in SYSTEM_PLAN
    assert "не перезаписывай" in SYSTEM_PLAN.lower()
    assert "пользовательские изменения" in SYSTEM_PLAN


def test_common_policy_lives_in_command_style() -> None:
    from agent_coder.rules import load_command_style_standard

    text = load_command_style_standard()
    assert "При существенной неоднозначности" in text
    assert "Не устанавливай и не обновляй зависимости" in text
    assert "без явной просьбы пользователя" in text
    assert "не выдавай непроверенный результат за проверенный" in text


def test_work_state_policy_has_one_canonical_source() -> None:
    from agent_coder.agent.prompts import _WORK_STATE_RULE

    assert "Просьбу пользователя и рутинные шаги не записывай" in _WORK_STATE_RULE


def test_unified_prompt_describes_task_workflow() -> None:
    """Смысловые маркеры вместо дословных строк (устойчиво к рефакторингу).

    Проверяем, что ключевые контракты промпта присутствуют:
    формат ответа, минимальный scope, целевая проверка, обрезанный вывод.
    """
    markers = [
        "Формат финального ответа",  # правило 9
        "Как проверено",  # правило 9
        "ограничивайся минимальным scope",  # вводный абзац
        "Для узкой правки запускай одну целевую проверку",  # правило 8
        "Обрезанный вывод уточняй по истории",  # правило 8
    ]
    for m in markers:
        assert m in SYSTEM_PLAN, f"маркер отсутствует в SYSTEM_PLAN: {m!r}"
