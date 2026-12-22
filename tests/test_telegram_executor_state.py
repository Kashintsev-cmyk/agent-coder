import pytest

from agent_coder.telegram import executor_state as state


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "executors.json")
    monkeypatch.delenv("TELEGRAM_CODEX_ENABLED", raising=False)


def test_default_executor():
    assert state.get_executor(100) == "agent"
    assert not state.codex_enabled()


def test_disabled_codex(monkeypatch):
    monkeypatch.setattr(state, "codex_cli_available", lambda: False)
    with pytest.raises(ValueError):
        state.set_executor(100, "codex")
    assert state.get_executor(100) == "agent"


def test_executor_persistence(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    state.set_executor(100, "codex")
    assert state.get_executor(100) == "codex"


def test_chat_isolation(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    state.set_executor(100, "codex")
    state.set_codex_session(100, "session-a")
    assert state.get_executor(200) == "agent"
    assert state.get_codex_session(200) is None


def test_switch_preserves_session(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    state.set_executor(100, "codex")
    state.set_codex_session(100, "session-a")
    state.set_executor(100, "agent")
    assert state.get_codex_session(100) == "session-a"


def test_no_silent_fallback(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    state.set_executor(100, "codex")
    monkeypatch.delenv("TELEGRAM_CODEX_ENABLED")
    assert not state.codex_enabled()
    assert state.get_executor(100) == "codex"


def test_clear_session():
    state.set_codex_session(100, "session-a")
    state.clear_codex_session(100)
    assert state.get_codex_session(100) is None


def test_corrupted_state():
    state.STATE_PATH.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        state.get_executor(100)
