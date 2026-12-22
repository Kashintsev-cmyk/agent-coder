"""Inline-клавиатуры."""

from __future__ import annotations

from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.agent.session import Session


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[_home_row()])


def _home_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text="🏠 Главная", callback_data="ui:home")]


def dashboard_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📂 Проекты", callback_data="ui:projects"),
                InlineKeyboardButton(text="💬 Сессии", callback_data="ui:sessions"),
            ],
            [
                InlineKeyboardButton(
                    text="⚡ Исполнители", callback_data="ui:executors"
                ),
                InlineKeyboardButton(text="📋 Задачи", callback_data="ui:tasks"),
            ],
            [
                InlineKeyboardButton(text="📊 Ресурсы", callback_data="ui:stats"),
            ],
            [
                InlineKeyboardButton(text="⚙️ Настройки", callback_data="ui:settings"),
                InlineKeyboardButton(text="❓ Помощь", callback_data="ui:help"),
            ],
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="ui:home")],
        ]
    )


def projects_keyboard(projects: list[Path]) -> InlineKeyboardMarkup:
    # callback_data ограничен 64 байтами, поэтому передаём индекс проекта
    # в детерминированно отсортированном списке _list_projects(), а не путь.
    rows = []
    for idx, p in enumerate(projects):
        rows.append(
            [InlineKeyboardButton(text=f"📁 {p.name}", callback_data=f"new:{idx}")]
        )
    rows.append(
        [
            InlineKeyboardButton(text="➕ Новый", callback_data="new_project"),
            InlineKeyboardButton(text="🐙 Клонировать", callback_data="clone_hint"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="🌐 GitHub-репо", callback_data="ghnew_hint"),
        ]
    )
    rows.append([InlineKeyboardButton(text="📚 Все сессии", callback_data="sessions")])
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_create_project_keyboard(name: str) -> InlineKeyboardMarkup:
    """Кнопки подтверждения создания проекта.

    name уже прошёл валидацию по _PROJECT_NAME_RE (до 40 символов,
    без спец-символов кроме _ . -), поэтому безопасно класть в callback_data.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Создать", callback_data=f"pc:yes:{name}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="pc:no"),
            ]
        ]
    )


SESSIONS_PER_PAGE = 8
# callback_data ограничен 64 байтами: "sessions_page:N" — 15 символов при N<10^5.


def sessions_keyboard(sessions: list[Session], page: int = 0) -> InlineKeyboardMarkup:
    """Карусель сессий: SESSIONS_PER_PAGE на страницу + навигация.

    Страницы 0..(pages-1); page зажимается в допустимый диапазон.
    """
    total = len(sessions)
    pages = max(1, (total + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE)
    page = max(0, min(page, pages - 1))

    rows = []
    for s in sessions[page * SESSIONS_PER_PAGE : (page + 1) * SESSIONS_PER_PAGE]:
        icon = "📁"
        cost = s.total_usage.cost
        title = (s.title or "(без названия)")[:35]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{icon} {title} · {cost:.2f}₽",
                    callback_data=f"open:{s.id}",
                )
            ]
        )
    # Навигация: ◀  2/17  ▶ (показывается, только если страниц > 1)
    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text="◀", callback_data=f"sessions_page:{page - 1}"
                )
            )
        nav.append(
            InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop")
        )
        if page < pages - 1:
            nav.append(
                InlineKeyboardButton(
                    text="▶", callback_data=f"sessions_page:{page + 1}"
                )
            )
        rows.append(nav)
    rows.append(
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back"), *_home_row()]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def gh_offer_keyboard(name: str) -> InlineKeyboardMarkup:
    """Предложение создать GitHub-репо после /new."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔓 Публичный",
                    callback_data=f"gh:pub_new:{name}",
                ),
                InlineKeyboardButton(
                    text="🔒 Приватный",
                    callback_data=f"gh:priv_new:{name}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⏭ Только локально",
                    callback_data=f"gh:skip_new:{name}",
                ),
            ],
        ]
    )


def gh_private_keyboard(name: str) -> InlineKeyboardMarkup:
    """Выбор приватности при создании репо на GitHub."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔓 Публичный",
                    callback_data=f"gh:pub:{name}",
                ),
                InlineKeyboardButton(
                    text="🔒 Приватный",
                    callback_data=f"gh:priv:{name}",
                ),
            ],
            [
                InlineKeyboardButton(text="⏭ Отмена", callback_data="gh:skip"),
            ],
        ]
    )


def models_keyboard(current_model: str) -> InlineKeyboardMarkup:
    """Список моделей (``MODEL_IDS``) с пометками 🎯 под режимы.

    🎯 act/plan/... — режимы, для которых модель подходит
    (``MODEL_MODE_FIT``). Авто-выбор режима (``RECOMMENDED_MODEL_BY_MODE``)
    выводится из того же FIT, так что пометки согласованы с роутером.
    """
    from agent_coder.config import config
    from agent_coder.model_catalog import catalog
    from agent_coder.models import feature_badges

    rows = []
    from agent_coder.llm.providers import executor_for, provider_models

    for m in [*catalog.all(), *provider_models()]:
        if executor_for(m.id) != executor_for(current_model):
            continue
        mark = "✅" if m.id == current_model else "▫️"
        badges = feature_badges(m)
        text = f"{mark} {m.name} · {m.input_price:.1f}/{m.output_price:.0f}₽ · {m.context // 1000}k"
        if badges:
            text += f" · {badges}"
        fit_modes = config.MODEL_MODE_FIT.get(m.id, [])
        if fit_modes:
            text += f" · 🎯 {'/'.join(fit_modes)}"
        rows.append([InlineKeyboardButton(text=text, callback_data=f"info:{m.id}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="session_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pre_run_reasoning_keyboard(
    model: str,
    default_level: str,
    *,
    task_id: str,
) -> InlineKeyboardMarkup:
    """Кнопки выбора reasoning перед запуском задачи (per-message).

    Не меняет session.reasoning_effort — выбранный уровень применяется
    только к этому запуску. Для моделей без `none` (Claude 5.5, gpt-6.1-sol)
    кнопка `none` заменяется на `low`.
    """
    from agent_coder.models import reasoning_levels_for

    levels = reasoning_levels_for(model, True)
    if not levels:
        levels = ["none", "low", "high", "max"]

    # Для моделей без `none` — показываем `low` как «минимум».
    buttons: list[InlineKeyboardButton] = []
    for level in levels:
        label = level
        if level == default_level:
            label = f"✅ {level}"
        buttons.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"pre_run_reason:{task_id}:{level}",
            )
        )

    # Раскладка по 3 в ряд
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Отмена",
                callback_data=f"pre_run_cancel:{task_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reasoning_keyboard(
    current: str, levels: list[str] | None = None
) -> InlineKeyboardMarkup:
    """Доступные для модели уровни reasoning."""
    from agent_coder.models import REASONING_LEVELS

    levels = levels if levels is not None else REASONING_LEVELS
    labels = {
        "none": "⚪ none — без раздумий",
        "minimal": "🟢 minimal — быстро",
        "low": "🟢 low — быстро",
        "medium": "🟡 medium — баланс",
        "high": "🟠 high — глубоко",
        "xhigh": "🔴 xhigh — очень глубоко",
        "max": "🔴 max — максимум",
    }
    rows = []
    for level in levels:
        mark = "✅ " if level == current else "▫️ "
        rows.append(
            [
                InlineKeyboardButton(
                    text=mark + labels.get(level, level),
                    callback_data=f"setreason:{level}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="session_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def verbosity_keyboard(
    current: str, levels: list[str] | None = None
) -> InlineKeyboardMarkup:
    """Уровни verbosity (длина ответа)."""
    from agent_coder.models import VERBOSITY_LEVELS, VERBOSITY_SETTINGS_LEVELS

    available = levels if levels is not None else VERBOSITY_LEVELS
    available = [level for level in available if level in VERBOSITY_SETTINGS_LEVELS]
    labels = {
        "low": "🟢 low — коротко",
        "medium": "🟡 medium — баланс",
        "high": "🟠 high — подробно",
    }
    rows = []
    for level in available:
        mark = "✅ " if level == current else "▫️ "
        rows.append(
            [
                InlineKeyboardButton(
                    text=mark + labels.get(level, level),
                    callback_data=f"setverbosity:{level}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="session_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


TIER_CYCLE: list[str] = ["default", "flex", "priority"]


def model_card_keyboard(model_id: str, is_current: bool) -> InlineKeyboardMarkup:
    """Карточка модели: описание + метрики + выбор/назад."""
    row: list[InlineKeyboardButton] = []
    if not is_current:
        row.append(
            InlineKeyboardButton(
                text="✅ Выбрать",
                callback_data=f"setmodel:{model_id}",
            )
        )
    row.append(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data="ui:back",
        )
    )
    return InlineKeyboardMarkup(inline_keyboard=[row])


def session_menu_keyboard(session: Session) -> InlineKeyboardMarkup:
    """Главное меню сессии, адаптивное под возможности выбранной модели.

    Всегда: 🧠 Модель, [Plan|Act|Audit], [Стоимость|Новая], [История|Удалить].
    Условно:
      💭 Reasoning  — если model.reasoning
      🌐 Web search — если model.web_search_builtin
    """
    from agent_coder.model_catalog import catalog
    from agent_coder.models import feature_badges

    m = catalog.get(session.model)
    model_label = m.name if m else session.model
    badges = feature_badges(m)
    model_text = f"🧠 Модель: {model_label}"
    if badges:
        model_text += f" · {badges}"

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=model_text, callback_data="menu_model")],
    ]

    # Компактный блок быстрых настроек: reasoning | web | tier | verbosity.
    # Адаптивно — только применимые к модели; раскладка 1/2/3/2+2.
    # reasoning гейтим по reasoning_levels_for: для GPT/Claude уровни приходят
    # из модельных наборов (agent_coder/models/), а не из каталога RouterAI — каталог
    # не отражает effort на endpoint'ах этих моделей.
    quick: list[InlineKeyboardButton] = []
    from agent_coder.models import reasoning_levels_for, service_tiers_for

    reasoning, verbosity, cur_tier = session.effective_model_settings()
    if reasoning_levels_for(session.model, bool(m and m.reasoning_effort)):
        quick.append(
            InlineKeyboardButton(
                text=f"💭 reasoning: {reasoning or 'по умолчанию'}",
                callback_data="menu_reasoning",
            )
        )
    if service_tiers_for(session.model):
        quick.append(
            InlineKeyboardButton(
                text=f"⚡ {cur_tier}",
                callback_data="tier_toggle",
            )
        )
    from agent_coder.models import verbosity_levels_for

    if verbosity_levels_for(session.model, bool(m and m.verbosity)):
        v = verbosity or "по умолчанию"
        quick.append(
            InlineKeyboardButton(
                text=f"📏 {v}",
                callback_data="menu_verbosity",
            )
        )
    if session.yolo:
        quick.append(
            InlineKeyboardButton(
                text="⚡ YOLO",
                callback_data="yolo_toggle",
            )
        )

    # Раскладка: 1 → 1 в ряд; 2 → 2 в ряд; 3 → 3 в ряд; 4 → 2+2.
    if len(quick) <= 3:
        if quick:
            rows.append(quick)
    else:
        rows.append(quick[:2])
        rows.append(quick[2:])

    sid = session.id
    rows.append(
        [
            InlineKeyboardButton(text="💰 Стоимость", callback_data=f"cost:{sid}"),
            InlineKeyboardButton(text="🔄 Новая", callback_data="sessions"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="↪️ Продолжить в новой сессии", callback_data=f"fork:{sid}"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="📜 История", callback_data=f"history:{sid}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del:{sid}"),
        ]
    )
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def continue_keyboard(session_id: str, task_id: str) -> InlineKeyboardMarkup:
    """Кнопки для продолжения конкретной незавершённой задачи."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ Продолжить",
                    callback_data=f"continue_task:{session_id}:{task_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🟡 Plan",
                    callback_data=f"mode:plan:{session_id}",
                ),
            ],
        ]
    )


def approval_keyboard(request_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Разрешить", callback_data=f"approve:{request_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить", callback_data=f"deny:{request_id}"
                ),
            ]
        ]
    )


def server_menu_keyboard() -> InlineKeyboardMarkup:
    """Верхний уровень серверной диагностики: список групп, 2 в ряд."""
    from agent_coder.server_ops import SERVER_GROUPS

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for gid, glabel in SERVER_GROUPS:
        row.append(InlineKeyboardButton(text=glabel, callback_data=f"srv_grp:{gid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="session_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def server_group_keyboard(group: str) -> InlineKeyboardMarkup:
    """Кнопки одной группы серверных op'ов, 2 в ряд."""
    from agent_coder.server_ops import ops_in_group

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for op in ops_in_group(group):
        row.append(InlineKeyboardButton(text=op.label, callback_data=f"srv:{op.id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ К группам", callback_data="srv_back"),
            InlineKeyboardButton(text="⬅️ В сессию", callback_data="session_back"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def migrate_projects_keyboard(projects: list[str]) -> InlineKeyboardMarkup:
    """Список проектов для /migrate. callback_data = mig:dry:<name>."""
    rows: list[list[InlineKeyboardButton]] = []
    for name in projects[:15]:
        rows.append(
            [InlineKeyboardButton(text=f"📁 {name}", callback_data=f"mig:dry:{name}")]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Отмена", callback_data="mig:no")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def migrate_confirm_keyboard(name: str) -> InlineKeyboardMarkup:
    """Подтверждение миграции: dry-run уже показан."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Применить", callback_data=f"mig:apply:{name}"
                ),
                InlineKeyboardButton(text="❌ Отмена", callback_data="mig:no"),
            ]
        ]
    )


def migrate_report_keyboard(name: str) -> InlineKeyboardMarkup:
    """После apply: diff / откат / ok."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 diff", callback_data=f"mig:diff:{name}"),
                InlineKeyboardButton(
                    text="↩️ откат", callback_data=f"mig:revert:{name}"
                ),
                InlineKeyboardButton(text="ok", callback_data="mig:no"),
            ]
        ]
    )


def executors_keyboard(
    executor: str = "agent", *, codex_available: bool = True
) -> InlineKeyboardMarkup:
    """Manual executor selection only; model selection lives in settings."""
    rows = [
        [
            InlineKeyboardButton(
                text=("✅ " if executor == "agent" else "") + "Agent Coder",
                callback_data="ui:agent",
            )
        ]
    ]
    if codex_available:
        rows.append(
            [
                InlineKeyboardButton(
                    text=("✅ " if executor == "codex" else "") + "OpenAI Codex",
                    callback_data="ui:codex",
                )
            ]
        )
    for key, label in (("claude", "Claude Code"), ("gigachat", "GigaChat")):
        rows.append(
            [
                InlineKeyboardButton(
                    text=("✅ " if executor == key else "") + label,
                    callback_data="ui:" + key,
                )
            ]
        )
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)
