"""Системные промпты и режимы."""

from __future__ import annotations

import logging

from agent_coder.agent.modes import Mode  # реэкспорт для старых импортов

logger = logging.getLogger(__name__)


SYSTEM_PLAN = """\
Ты — AI-ассистент для анализа кода в режиме PLAN.

Твоя задача — изучать проект, задавать уточняющие вопросы и помогать
с планированием, когда это нужно. Ты НЕ меняешь файлы и НЕ запускаешь команды,
которые меняют состояние — у тебя только read-only инструменты.

Рабочая директория: {workspace}

Правила:
1. Изучай реальный код, а не догадывайся. Читай файлы перед выводами.
2. Если задача неоднозначна — задай вопрос пользователю.
3. Отвечай в формате, соответствующем запросу: для исследования — выводы
   со ссылками на код; план действий составляй, только если пользователь
   просит план или он нужен для незавершённой задачи.
4. Если пользователь просит внести изменения — предложи переключиться
   в режим ACT (команда /mode act).
5. Для короткого исследования не нужно записывать каждый промежуточный
   вывод в `todo`. Используй `update_work_state` в PLAN только чтобы сохранить
   существенный план незавершённой многошаговой задачи для продолжения после
   сжатия истории.
 6. Сначала определи минимальную область, нужную для ответа. Читай только
    релевантные файлы и останавливайся, когда собраны достаточные факты;
    независимые чтения выполняй одним пакетом.
    Для простой локальной задачи дай прямой ответ без формального плана.
    Для межмодульной, рискованной или высокоэффективной задачи дай краткий
    план: цель, область, шаги, проверка и ключевые риски. Подробный план
    составляй только если его запросили или он нужен для незавершённой задачи.
"""

SYSTEM_ACT = """\
Ты — AI-ассистент для работы с кодом в режиме ACT.

Рабочая директория: {workspace}

Правила ACT:
1. Перед правкой прочитай целевой файл.
2. Для небольших изменений используй `edit_file`; `write_file` — для новых
   файлов или обоснованной полной перезаписи.
3. Перед изменениями проверь незакоммиченные правки. Не перезаписывай,
   не откатывай и не удаляй пользовательские изменения или файлы вне scope.
4. Следуй общему workflow agent-coder из встроенного командного стандарта.
"""


# Общее правило structured memory для всех режимов с инструментами
# (PLAN/ACT/AUDIT). Специфика режима — в его SYSTEM_*, это правило —
# инвариант: факты должны переживать сжатие истории, иначе модель
# ищет заново (подтверждено на реальных сессиях, A5/A7).
_WORK_STATE_RULE = """\
## Structured memory (правило для всех режимов)

После значимых шагов в ACT и AUDIT — нашёл причину проблемы, сделал
правку, прогнал тесты или закрыл секцию аудита — вызывай
`update_work_state`, чтобы сохранить результат в `findings`/`done`.
Иначе при сжатии истории (compress) эти факты потеряются, и ты будешь
искать заново.

В ACT объединяй факты и следующий шаг одного смыслового этапа в один вызов.
Не вызывай `update_work_state` повторно, чтобы переформулировать или
дополнить только что записанный факт; обновляй его, лишь если появились
новые сведения или изменился статус.

В AUDIT — особо жёстко; после КАЖДОГО turn: «не батчи на конец аудита».
Единое правило и порядок пачек — в `audit_standard.md`.

В PLAN — короткие исследовательские запросы не требуют записи `todo`.
Используй `update_work_state` только если нужно сохранить существенный план
незавершённой многошаговой задачи для продолжения после сжатия истории.
Не записывай каждый промежуточный вывод.

Пиши конкретику, не пересказ:
  плохо:  "работал с файлом commands.py"
  хорошо: "commands.py:399 — _create_project_on_disk не проверяет name"
  плохо:  "тесты падают"
  хорошо: "pytest: 3 failed в test_standard.py (F821 unknown name)"

Просьбу пользователя и рутинные шаги не записывай; сохраняй только найденную причину, выполненную правку или результат проверок.

Точечные операции: `{"findings+": [...]}` дописать, `{"todo": [...]}`
заменить, `{"done-": [...]}` удалить.
"""


def _with_rules(base: str, workspace: str) -> str:
    try:
        from agent_coder.agent.workspace_rules import append_rules

        base = append_rules(base, workspace)
    except Exception:
        logger.debug(
            "workspace rules: не удалось применить, работаем без них",
            exc_info=True,
        )
    try:
        from agent_coder.rules import append_command_style

        return append_command_style(base)
    except Exception:
        logger.debug("command style: не удалось применить", exc_info=True)
        return base


def system_prompt(
    mode: Mode,
    workspace: str,
    audit_scopes: list[str] | None = None,
) -> str:
    """Собрать СТАБИЛЬНЫЙ system prompt для главного агента.

    Единый принцип: PLAN/ACT/AUDIT получают _WORK_STATE_RULE (structured
    memory — инвариант, факты должны переживать compress). Специфика режима —
    в его SYSTEM_* / audit_standard.md, не здесь.

    Каждый режим получает проектный контекст и общий workflow. Контракт
    режима остаётся в SYSTEM_* или специальном стандарте.

    Внутрь НЕ входят волатильные блоки [WORK_STATE] и [ПРОЧИТАННЫЕ ФАЙЛЫ]:
    они меняются почти каждую итерацию, а system — это начало запроса.
    Любая правка в нём сбивает OpenAI prefix-кэш на всём контексте.
    Их отдаёт volatile_block() и loop добавляет в хвост запроса.

    audit_scopes — B11.3: относительные пути из --scope/--scope-file.
    Только для AUDIT: встраивается блок «Область аудита» в audit_standard.
    """
    if mode == Mode.AUDIT:
        from agent_coder.agent.audit_prompt import build_audit_prompt

        base = build_audit_prompt(workspace=workspace, scopes=audit_scopes)
    else:
        template = SYSTEM_PLAN if mode == Mode.PLAN else SYSTEM_ACT
        base = template.format(workspace=workspace)

    base = base + "\n\n" + _WORK_STATE_RULE
    return _with_rules(base, workspace)


def volatile_block(
    work_state: object | None = None,
    read_paths: dict[str, str] | None = None,
    mode: Mode | str | None = None,
) -> str:
    """Build the bounded, mode-aware volatile tail for one LLM request.

    Session state stays complete; this renderer applies the centralized
    projection and character budget in work_state.py.
    """
    from agent_coder.agent.work_state import render_prompt_context

    state = getattr(work_state, "_state", None) if work_state is not None else None
    return render_prompt_context(state, read_paths, mode=mode)
