"""Menu for agents behind the core (Claude Code, Codex): model, effort, dialog.

Every choice comes from the agent CLI's own catalog (`adapter.models()`).
"""

from __future__ import annotations

from html import escape
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from agent_coder.core.adapters.base import AgentAdapter, ModelInfo
from agent_coder.telegram import executor_state as state

NAMES = {"claude": "Claude Code", "codex": "OpenAI Codex"}
# Codex config values; its catalog reports only support and the default.
VERBOSITY = ("low", "medium", "high")
# Claude app hints; Codex marks the default level of the chosen model.
CLAUDE_HINTS = {"medium": " · рекомендуется", "max": " · ⚠️ 4× лимита"}
# Models that need paid usage credits on the Pro plan go last.
CREDIT_MODELS = {"fable"}


def _adapter(agent: str) -> AgentAdapter:
    from agent_coder.telegram.core_task import adapter

    return adapter(agent)


def _button(label: str, action: str) -> InlineKeyboardButton:
    from agent_coder.telegram.control_menu import button

    return button(label, action)


def _panel(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    from agent_coder.telegram.control_menu import panel

    return panel(rows)


def _label(level: str) -> str:
    return level  # values as the CLI names them


def _effort_label(agent: str, model: ModelInfo | None, level: str) -> str:
    if agent == "claude":
        return _label(level) + CLAUDE_HINTS.get(level, "")
    default = " · по умолчанию" if model and level == model.default_effort else ""
    return _label(level) + default


def settings(chat: int, agent: str) -> tuple[list[ModelInfo], ModelInfo | None]:
    models = sorted(_adapter(agent).models(), key=lambda m: m.slug in CREDIT_MODELS)
    slug = state.pref(chat, f"{agent}_model")
    return models, next((m for m in models if m.slug == slug), None)


def _efforts(agent: str, models: list[ModelInfo], model: ModelInfo | None):
    if model is not None:
        return model.efforts
    # Claude lists the same levels for every alias.
    return models[0].efforts if agent == "claude" and models else ()


def _value(chosen: str, default: str | None) -> str:
    if chosen:
        return escape(_label(chosen))
    return "по умолчанию" + (f" ({escape(_label(default))})" if default else "")


def dashboard(
    chat: int, agent: str, project: Path | None, note: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    from agent_coder.telegram.core_task import running, usage_line

    models, model = settings(chat, agent)
    lines = [
        "⚡ <b>AGENT CODER 2.0</b>\n",
        f"📂 Проект: <b>{escape(project.name) if project else '—'}</b>",
        f"🧠 Исполнитель: <b>{NAMES[agent]}</b>",
        f"🤖 Модель: {escape(model.name) if model else 'по умолчанию'}",
        "🎚 Усилие: "
        + _value(
            state.pref(chat, f"{agent}_effort"), model.default_effort if model else None
        ),
    ]
    if agent == "codex":
        lines.append(
            "📝 Подробность: "
            + _value(
                state.pref(chat, f"{agent}_verbosity"),
                model.default_verbosity if model else None,
            )
        )
    if model and model.context_window:
        lines.append(f"📐 Контекст модели: {model.context_window:,}".replace(",", " "))
    dialog = project and state.get_core_session(chat, agent, project)
    lines.append("💬 Диалог: " + ("продолжается" if dialog else "новый"))
    lines.append(
        "📡 Статус: <b>"
        + ("Выполняется" if running(chat) else "Ожидание задачи")
        + "</b>"
    )
    if project:
        usage = usage_line(state.get_core_usage(chat, agent, project))
        if usage:
            lines.append(escape(usage))
    lines.append("")
    if note:
        lines.append(note)
    lines.append("Выбери проект." if project is None else "Отправь задачу текстом.")
    rows = [
        [_button("🤖 Модель", "core_model"), _button("🎚 Усилие", "core_effort")],
        ([_button("📝 Подробность", "core_verb")] if agent == "codex" else [])
        + [_button("🆕 Новый диалог", "core_new")],
        [_button("📂 Проекты", "projects"), _button("⚡ Исполнители", "executors")],
        [_button("🔄 Обновить", "home")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def screen(
    chat: int, agent: str, name: str, arg: str, project: Path | None
) -> tuple[str, InlineKeyboardMarkup]:
    models, model = settings(chat, agent)
    if name == "home":
        return dashboard(chat, agent, project)

    if name == "core_model":
        slug = state.pref(chat, f"{agent}_model")
        rows = [
            [_button(("✅ " if not slug else "") + "По умолчанию", "core_model_set:")]
        ] + [
            [
                _button(
                    ("✅ " if m.slug == slug else "")
                    + m.name
                    + (" · 💳 кредиты" if m.slug in CREDIT_MODELS else ""),
                    "core_model_set:" + m.slug,
                )
            ]
            for m in models
        ]
        text = "🤖 <b>Модель</b> · " + NAMES[agent]
        if not models:
            text += "\nCLI не вернул список моделей, используется модель по умолчанию."
        return text, _panel(rows)

    if name == "core_model_set":
        chosen = next((m for m in models if m.slug == arg), None)
        if arg and chosen is None:
            raise ValueError("Unknown model")
        state.update(chat, **{f"{agent}_model": arg})
        effort = state.pref(chat, f"{agent}_effort")
        if effort and effort not in _efforts(agent, models, chosen):
            state.update(chat, **{f"{agent}_effort": ""})
        return dashboard(chat, agent, project)

    if name == "core_effort":
        levels = _efforts(agent, models, model)
        if not levels:
            return dashboard(chat, agent, project, "Сначала выбери модель.")
        current = state.pref(chat, f"{agent}_effort")
        rows = [
            [
                _button(
                    ("✅ " if not current else "") + "По умолчанию", "core_effort_set:"
                )
            ]
        ] + [
            [
                _button(
                    ("✅ " if lvl == current else "")
                    + _effort_label(agent, model, lvl),
                    "core_effort_set:" + lvl,
                )
            ]
            for lvl in levels
        ]
        return "🎚 <b>Усилие</b> · " + NAMES[agent], _panel(rows)

    if name == "core_effort_set":
        if arg and arg not in _efforts(agent, models, model):
            raise ValueError("Unknown effort")
        state.update(chat, **{f"{agent}_effort": arg})
        return dashboard(chat, agent, project)

    if name == "core_verb" and agent == "codex":
        current = state.pref(chat, f"{agent}_verbosity")
        rows = [
            [_button(("✅ " if not current else "") + "По умолчанию", "core_verb_set:")]
        ] + [
            [_button(("✅ " if v == current else "") + v, "core_verb_set:" + v)]
            for v in VERBOSITY
        ]
        return "📝 <b>Подробность ответов</b> · " + NAMES[agent], _panel(rows)

    if name == "core_verb_set" and agent == "codex":
        if arg and arg not in VERBOSITY:
            raise ValueError("Unknown verbosity")
        state.update(chat, **{f"{agent}_verbosity": arg})
        return dashboard(chat, agent, project)

    if name == "core_new":
        if project is not None:
            state.clear_core_session(chat, agent, project)
            state.clear_core_usage(chat, agent, project)
        return dashboard(chat, agent, project, "🆕 Начат новый диалог.")

    raise ValueError("Unknown menu action")
