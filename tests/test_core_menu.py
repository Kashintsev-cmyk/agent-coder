import pytest

from agent_coder.core.adapters.base import ModelInfo
from agent_coder.telegram import core_menu
from agent_coder.telegram import executor_state as state

CHAT = 42
A = ModelInfo("gpt-a", "GPT-A", ("low", "ultra"), "low", True, "medium", 500000)
B = ModelInfo("gpt-b", "GPT-B", ("low", "high"), "high", True, None, 272000)


class Fake:
    def __init__(self, models):
        self._models = models

    def models(self):
        return self._models


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    fakes = {
        "codex": Fake([A, B]),
        "claude": Fake([ModelInfo("opus", "Opus", ("low", "max"))]),
    }
    monkeypatch.setattr(core_menu, "_adapter", lambda agent: fakes[agent])
    project = tmp_path / "proj"
    project.mkdir()
    return project


def test_dashboard_shows_codex_settings(env):
    state.update(CHAT, codex_model="gpt-a", codex_effort="ultra")
    text, markup = core_menu.screen(CHAT, "codex", "home", "", env)
    assert "GPT-A" in text and "ultra" in text and "500 000" in text
    assert "Подробность: по умолчанию (medium)" in text
    actions = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "ui:core_verb" in actions and "ui:core_new" in actions


def test_claude_has_no_verbosity(env):
    text, markup = core_menu.screen(CHAT, "claude", "home", "", env)
    actions = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "Подробность" not in text and "ui:core_verb" not in actions
    with pytest.raises(ValueError):
        core_menu.screen(CHAT, "claude", "core_verb", "", env)


def test_model_change_drops_unsupported_effort(env):
    state.update(CHAT, codex_model="gpt-a", codex_effort="ultra")
    core_menu.screen(CHAT, "codex", "core_model_set", "gpt-b", env)
    assert state.pref(CHAT, "codex_model") == "gpt-b"
    assert state.pref(CHAT, "codex_effort") == ""
    with pytest.raises(ValueError):
        core_menu.screen(CHAT, "codex", "core_model_set", "nope", env)


def test_effort_levels_come_from_model(env):
    text, _ = core_menu.screen(CHAT, "codex", "core_effort", "", env)
    assert "Сначала выбери модель" in text
    state.update(CHAT, codex_model="gpt-a")
    _, markup = core_menu.screen(CHAT, "codex", "core_effort", "", env)
    actions = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "ui:core_effort_set:ultra" in actions
    with pytest.raises(ValueError):
        core_menu.screen(CHAT, "codex", "core_effort_set", "max", env)


def test_new_dialog_clears_session_and_usage(env):
    state.set_core_session(CHAT, "claude", env, "s1")
    state.add_core_usage(CHAT, "claude", env, {"output_tokens": 5})
    text, _ = core_menu.screen(CHAT, "claude", "core_new", "", env)
    assert "новый диалог" in text.lower()
    assert state.get_core_session(CHAT, "claude", env) is None
    assert state.get_core_usage(CHAT, "claude", env) == {}


def test_labels_and_credit_models_last(env, monkeypatch):
    claude = [
        ModelInfo("fable", "Fable", ("medium", "max")),
        ModelInfo("opus", "Opus", ("medium", "max")),
    ]
    fakes = {"claude": Fake(claude), "codex": Fake([A, B])}
    monkeypatch.setattr(core_menu, "_adapter", lambda agent: fakes[agent])
    _, markup = core_menu.screen(CHAT, "claude", "core_model", "", env)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels.index("Opus") < labels.index("Fable · 💳 кредиты")
    _, markup = core_menu.screen(CHAT, "claude", "core_effort", "", env)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert "medium · рекомендуется" in labels and "max · ⚠️ 4× лимита" in labels
    state.update(CHAT, codex_model="gpt-a")
    _, markup = core_menu.screen(CHAT, "codex", "core_effort", "", env)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert "low · по умолчанию" in labels and "ultra" in labels
