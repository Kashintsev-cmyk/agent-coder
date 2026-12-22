from types import SimpleNamespace

from agent_coder.telegram.dashboard import render_dashboard
from agent_coder.telegram.keyboards import dashboard_keyboard


def test_empty_dashboard():
    text = render_dashboard(None, running=False)
    assert "AGENT CODER 2.0" in text
    assert "Ожидание задачи" in text


def test_dashboard_escapes_session_fields():
    session = SimpleNamespace(
        project="<project>", workspace="/tmp/project", title="a & b", model="m", id="id"
    )
    text = render_dashboard(session, running=True)
    assert "&lt;project&gt;" in text
    assert "a &amp; b" in text
    assert "Выполняется" in text


def test_dashboard_callbacks():
    buttons = [b for row in dashboard_keyboard().inline_keyboard for b in row]
    callbacks = [b.callback_data for b in buttons]
    assert set(callbacks) == {
        "ui:projects",
        "ui:sessions",
        "ui:settings",
        "ui:tasks",
        "ui:git",
        "ui:executors",
        "ui:stats",
        "ui:help",
        "ui:home",
    }
    assert all(c is not None and len(c.encode()) <= 64 for c in callbacks)


def test_executors_default_model():
    from agent_coder.telegram.dashboard import render_executors

    text = render_executors(None)
    from agent_coder.config import config

    assert config.DEFAULT_MODEL_ID in text
    assert "недоступен" in text


def test_executors_selected_model():
    from agent_coder.telegram.dashboard import render_executors

    session = SimpleNamespace(model="<custom-model>")
    text = render_executors(session)
    assert "&lt;custom-model&gt;" in text
    assert "недоступен" in text


def test_executors_keyboard():
    from agent_coder.telegram.keyboards import executors_keyboard

    callbacks = {
        button.callback_data
        for row in executors_keyboard().inline_keyboard
        for button in row
    }
    assert callbacks == {"ui:codex", "ui:agent", "ui:claude", "ui:gigachat", "ui:home"}
