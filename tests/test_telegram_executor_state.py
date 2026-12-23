import pytest

from agent_coder.telegram import executor_state as state


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "executors.json")
    monkeypatch.setattr(state, "codex_cli_available", lambda: True)


def test_default_executor():
    assert state.get_executor(100) == "agent"


def test_disabled_codex(monkeypatch):
    monkeypatch.setattr(state, "codex_cli_available", lambda: False)
    with pytest.raises(ValueError):
        state.set_executor(100, "codex")
    assert state.get_executor(100) == "agent"


def test_executor_persistence():
    state.set_executor(100, "codex")
    assert state.get_executor(100) == "codex"


def test_chat_isolation():
    state.set_executor(100, "codex")
    assert state.get_executor(200) == "agent"


def test_ollama_selection_maps_to_claude():
    state.update(100, executor="ollama")
    assert state.get_executor(100) == "claude"


def test_corrupted_state():
    state.STATE_PATH.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        state.get_executor(100)


def test_legacy_gigachat_selection_maps_to_agent():
    state.update(100, executor="gigachat")
    assert state.get_executor(100) == "agent"


@pytest.mark.parametrize("executor", ["ollama", "gigachat"])
def test_retired_executor_cannot_be_selected(executor):
    with pytest.raises(ValueError):
        state.set_executor(100, executor)
