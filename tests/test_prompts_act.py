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


def test_project_standard_is_limited_to_relevant_scope():
    text = " ".join(load_command_style_standard().split())
    assert "check_project_standard` запускай при аудите стандарта" in text
    assert "а не как обязательную проверку каждой задачи" in text


def test_work_state_policy_is_separate_from_common_workflow():
    assert "Просьбу пользователя и рутинные шаги не записывай" in _WORK_STATE_RULE


def test_active_prompt_describes_workflow_without_removed_modes():
    from agent_coder.agent.prompts import build_system_prompt

    text = build_system_prompt("/tmp")
    assert "Определяй характер работы по запросу пользователя" in text
    assert "не разрешает изменение файлов проекта" in text
    assert "PLAN — единственный рабочий режим" not in text
    assert "push через `run_command` требует" in text
    assert "При этом соблюдай подтверждения инструментов" in text
    assert "в AUDIT —" not in text
    assert "вердиктов в VERIFY" not in text
