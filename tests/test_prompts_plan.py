from agent_coder.agent.prompts import SYSTEM_PLAN


def test_plan_limits_exploration_to_relevant_scope():
    text = " ".join(SYSTEM_PLAN.split())
    assert "определи минимальную область" in text
    assert "независимые чтения выполняй одним пакетом" in text.lower()
    assert "останавливайся, когда собраны достаточные факты" in text


def test_plan_uses_complexity_to_decide_when_to_plan():
    """Структура плана и правило «подробный план — по запросу».

    Проверяем смысловые маркеры, не дословные предложения:
    рефакторинг промпта не должен ломать тест, если смысл сохранён.
    """
    text = " ".join(SYSTEM_PLAN.split())
    markers = [
        "Для простой локальной задачи дай прямой ответ без формального плана",
        "краткий план",
        "цель, область, шаги, проверка и ключевые риски",
        "Подробный план составляй",
        "запросили",
    ]
    for m in markers:
        assert m in text, f"маркер отсутствует в SYSTEM_PLAN: {m!r}"


def test_plan_selects_tools_by_task_and_avoids_automatic_reruns():
    text = " ".join(SYSTEM_PLAN.split())
    # Смысловые маркеры выбора инструментов, а не дословные предложения.
    assert "`read_files`" in text
    assert "найди объявление через `search`" in text
    assert "`read_file` только вокруг найденной строки" in text
    assert "`read_file.offset` отсчитывается с 0" in text
    assert "Не читай весь файл только ради одного метода" in text
    assert "Начинай с дерева/manifest" in text
    assert "изучай только релевантные пути" in text
    assert "list_files и search пропускают `.venv` и кеши" in text
    assert "документация SDK внутри `.venv`" in text
    assert (
        "точному пути только при явном запросе или обоснованной необходимости" in text
    )
    assert "Для содержимого файлов используй" in text
    assert "не запускай команды с возможными побочными эффектами повторно" in text
    assert "только по явной просьбе пользователя" in text
    assert "Создание и clone доступны через Telegram-flow" in text
    assert "`git add` выполняй через `run_command`" in text
    assert "push через `run_command` требует" in text


def test_plan_stops_after_minimal_validation_and_skips_unrequested_extras():
    text = " ".join(SYSTEM_PLAN.split())
    assert "не повторяй уже успешные чтения, проверки или команды" in text.lower()
    assert "Для узкой правки запускай одну целевую проверку" in text
    assert "Бенчмарк и другие необязательные дополнительные прогоны" in text
    assert "только по явной просьбе" in text
    assert "остановись и отчитайся" in text
