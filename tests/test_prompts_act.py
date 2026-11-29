from agent_coder.agent.prompts import _WORK_STATE_RULE
from agent_coder.rules import load_command_style_standard


def test_common_workflow_batches_independent_calls():
    text = load_command_style_standard()
    assert "Группируй независимые безопасные поиски и чтения" in text


def test_common_workflow_keeps_dependent_actions_sequential():
    text = load_command_style_standard()
    assert "Зависимые действия выполняй последовательно" in text
    normalized = " ".join(text.split())
    assert "Соблюдай exit code, разрешения и подтверждения инструментов" in normalized


def test_common_workflow_repeats_checks_only_when_needed():
    text = " ".join(load_command_style_standard().split())
    assert "повторяй их, только если затронутый код изменился" in text


def test_project_standard_cadence_has_one_canonical_source():
    text = " ".join(load_command_style_standard().split())
    assert "В ACT для задач по Python-проекту запускай `check_project_standard`" in text
    assert "Не повторяй checker после чтения, поиска, тестов" in text


def test_work_state_policy_is_separate_from_common_workflow():
    assert "Просьбу пользователя и рутинные шаги не записывай" in _WORK_STATE_RULE


def test_mode_output_contracts_coexist_with_common_workflow():
    text = load_command_style_standard()
    assert "Специальный стандарт режима задаёт его роль" in text
    assert "не ослабляй общие требования безопасности" in text
