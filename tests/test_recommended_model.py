"""Рекомендации моделей при смене пользовательского режима PLAN/ACT."""

from __future__ import annotations

from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.config import config
from agent_coder.telegram.handlers.commands import _apply_recommended_model


def _session(mode: Mode = Mode.PLAN, model: str | None = None) -> Session:
    return Session.new(
        workspace="/tmp",
        model=model or config.MODEL_MAIN,
        mode=mode,
    )


def test_recommended_map_covers_all_modes() -> None:
    """Каждый режим имеет рекомендацию, и она в CURATED."""
    assert set(config.RECOMMENDED_MODEL_BY_MODE) == {"plan"}
    for mode in (Mode.PLAN,):
        assert config.RECOMMENDED_MODEL_BY_MODE[mode.value] in config.CURATED_MODEL_IDS


def test_manual_choice_not_overridden() -> None:
    """model_manual=True — рекомендация НЕ перекрывает ручной выбор."""
    s = _session(Mode.PLAN, model="anthropic/claude-sonnet-5.5")
    s.model_manual = True
    s.mode = Mode.PLAN
    _apply_recommended_model(s)
    assert s.model == "anthropic/claude-sonnet-5.5"  # выбор пользователя


def test_new_session_uses_recommended_for_mode() -> None:
    """Session.new в project_utils — по режиму, не MODEL_MAIN."""
    # проверяем логику, которую использует project_utils
    for mode in (Mode.PLAN,):
        initial = config.RECOMMENDED_MODEL_BY_MODE[mode.value]
        s = Session.new(workspace="/tmp", model=initial, mode=mode)
        assert s.model == config.RECOMMENDED_MODEL_BY_MODE[mode.value]


def test_models_keyboard_marks_fit() -> None:
    """models_keyboard: 🎯 с режимами из MODEL_MODE_FIT.

    Модели, доступные в UI, совпадают с MODEL_IDS (catalog.all);
    пометки — из config (единое ядро, AGENTS.md).
    """
    from agent_coder.telegram.keyboards import models_keyboard

    kb = models_keyboard(current_model="__none__")
    texts = [
        row[0].text
        for row in kb.inline_keyboard
        if row and row[0].callback_data.startswith("info:")
    ]
    assert any("🎯 plan" in t for t in texts), (
        "нет пометки 🎯 act/plan для моделей PLAN/ACT"
    )


def test_model_mode_fit_valid() -> None:
    """MODEL_MODE_FIT: все модели ∈ MODEL_IDS, значения — непустые строки."""
    for mid, modes in config.MODEL_MODE_FIT.items():
        assert mid in config.MODEL_IDS, f"{mid!r} не в MODEL_IDS"
        assert modes, f"{mid!r}: пустой mode_fit"
        for m in modes:
            assert isinstance(m, str) and m, f"{mid!r}: некорректный режим {m!r}"


def test_session_new_model_manual_kwarg() -> None:
    """Session.new(model_manual=True) — явный выбор не перекрывается роутером.

    Регресс: CLI --model раньше не ставил model_manual, и router.resolve
    подменял модель на RECOMMENDED_MODEL_BY_MODE (AGENTS.md, B1).
    """
    s = Session.new(
        workspace="/tmp",
        model="vendor/custom",
        mode=Mode.PLAN,
        model_manual=True,
    )
    assert s.model == "vendor/custom"
    assert s.model_manual is True

    default = Session.new(
        workspace="/tmp",
        model=config.DEFAULT_MODEL_ID,
        mode=Mode.PLAN,
    )
    assert default.model_manual is False
