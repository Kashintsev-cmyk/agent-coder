"""Legacy mode metadata is discarded without losing session data."""

import pytest

from agent_coder.agent.session import Session
from agent_coder.agent.session_index import SessionMeta


@pytest.mark.parametrize("legacy_mode", ["plan", "act", "audit", "chat"])
def test_legacy_session_preserves_history(legacy_mode: str) -> None:
    session = Session.new(workspace="/tmp", model="test")
    session.messages = [
        {"role": "user", "content": "исправь функцию"},
        {"role": "assistant", "content": "сначала изучу файл"},
    ]
    data = session.to_dict()
    data["mode"] = legacy_mode
    original_messages = list(data["messages"])

    loaded = Session.from_dict(data)

    assert loaded.id == session.id
    assert loaded.model == session.model
    assert loaded.messages == original_messages
    assert "mode" not in loaded.to_dict()
    assert not hasattr(loaded, "mode")


def test_session_without_mode_roundtrip() -> None:
    session = Session.new(workspace="/tmp", model="test")
    data = session.to_dict()

    assert "mode" not in data
    loaded = Session.from_dict(data)
    assert loaded.id == session.id
    assert loaded.model == session.model


def test_light_session_has_no_mode() -> None:
    session = Session.new(workspace="/tmp", model="test")
    meta = SessionMeta.from_session(session)
    loaded = Session.from_meta(meta)

    assert loaded.id == session.id
    assert loaded.model == session.model
    assert not hasattr(meta, "mode")
    assert not hasattr(loaded, "mode")
