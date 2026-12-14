"""Страж: внутри хода _request_payload даёт идентичный префикс.

Если компакция начнёт сдвигать границу внутри хода — cache prefix
провайдера будет ломаться на каждом запросе (проблема из другого проекта).
"""

from __future__ import annotations

from agent_coder.agent.history_projection import _compactable_before


def _is_turn_start(msg):
    from agent_coder.agent.history_projection import _is_turn_start as f

    return f(msg)


def test_verification_reminder_not_turn_start():
    """Служебный user (verification_reminder) не двигает границу хода."""
    from agent_coder.agent.history_projection import _VERIFICATION_REMINDER_PREFIX

    msg = {"role": "user", "content": _VERIFICATION_REMINDER_PREFIX + "..."}
    assert not _is_turn_start(msg)


def test_plain_user_is_turn_start():
    assert _is_turn_start({"role": "user", "content": "задача"})


def test_compact_boundary_does_not_move_within_turn():
    """Внутри хода добавление tool results не сдвигает границу."""
    from agent_coder.agent.history_projection import _VERIFICATION_REMINDER_PREFIX

    history = [
        {"role": "user", "content": "задача 1"},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "tool_call_id": "c1", "content": "read result"},
        {"role": "user", "content": _VERIFICATION_REMINDER_PREFIX + "напоминание"},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "tool_call_id": "c2", "content": "read result 2"},
    ]
    boundary = _compactable_before(history)
    # Граница — первый user («задача 1»), а не verification_reminder.
    assert boundary == 0
    # Добавили ещё tool result внутри хода — граница та же.
    history.append({"role": "tool", "tool_call_id": "c3", "content": "r3"})
    assert _compactable_before(history) == boundary
