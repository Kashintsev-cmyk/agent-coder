"""Удалённые режимы в старых данных сессий мигрируют без потери загрузки."""

from dataclasses import replace

from agent_coder.agent.modes import Mode
from agent_coder.agent.session import Session
from agent_coder.agent.session_index import SessionMeta


def test_legacy_audit_session_loads_as_plan() -> None:
    session = Session.new(workspace="/tmp", model="test", mode=Mode.ACT)
    data = session.to_dict()
    data["mode"] = "audit"

    loaded = Session.from_dict(data)

    assert loaded.mode == Mode.PLAN
    assert loaded.id == session.id


def test_legacy_act_session_loads_as_plan_without_losing_history() -> None:
    session = Session.new(workspace="/tmp", model="test", mode=Mode.ACT)
    session.messages = [
        {"role": "user", "content": "исправь функцию"},
        {"role": "assistant", "content": "сначала изучу файл"},
    ]
    data = session.to_dict()
    original_messages = list(data["messages"])

    loaded = Session.from_dict(data)

    assert loaded.mode == Mode.PLAN
    assert loaded.messages == original_messages


def test_legacy_audit_session_meta_loads_as_plan() -> None:
    session = Session.new(workspace="/tmp", model="test", mode=Mode.ACT)
    meta = replace(SessionMeta.from_session(session), mode="audit")

    loaded = Session.from_meta(meta)

    assert loaded.mode == Mode.PLAN
    assert loaded.id == session.id


def test_legacy_act_session_meta_loads_as_plan() -> None:
    session = Session.new(workspace="/tmp", model="test", mode=Mode.ACT)
    meta = replace(SessionMeta.from_session(session), mode="act")

    loaded = Session.from_meta(meta)

    assert loaded.mode == Mode.PLAN
    assert loaded.id == session.id
