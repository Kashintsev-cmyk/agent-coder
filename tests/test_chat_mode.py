"""B10.b: CHAT удалён из enum, legacy 'chat' грузится без режима."""

from __future__ import annotations

from agent_coder.agent.session import Session


def test_legacy_chat_session_loads_without_mode() -> None:
    """B10.b: старый JSON с mode='chat' грузится без режима (compat)."""
    data = {
        "id": "x",
        "workspace": "/tmp",
        "model": "m",
        "mode": "chat",
        "messages": [],
        "total_usage": {"input_tokens": 0, "output_tokens": 0, "cost": 0.0},
    }
    s = Session.from_dict(data)
    assert "mode" not in s.to_dict()
