"""Тесты объединённой истории."""

from agent_coder.agent import history_archive
from agent_coder.agent.history_search import iter_history, message_id
from agent_coder.config import config


def test_active_history_without_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "second"},
    ]

    entries = list(iter_history("test-session", messages))

    assert [e.text for e in entries] == ["second", "first"]
    assert all(e.source == "active" for e in entries)


def test_message_id_survives_archiving(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    message = {
        "role": "tool",
        "tool_call_id": "call-123",
        "content": "result",
    }

    before = list(iter_history("test-session", [message]))[0]
    assert history_archive.append_messages("test-session", [message]) == 1
    after = list(iter_history("test-session"))[0]

    assert before.message_id == after.message_id
    assert before.text == after.text
    assert after.source == "archive"


def test_active_and_archive_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    duplicate = {"role": "assistant", "content": "duplicate"}
    archived = {"role": "user", "content": "archived"}

    history_archive.append_messages("test-session", [archived, duplicate])

    entries = list(iter_history("test-session", [duplicate]))

    assert len(entries) == 2
    assert entries[0].source == "active"
    assert entries[1].source == "archive"


def test_history_is_session_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    history_archive.append_messages(
        "other-session", [{"role": "user", "content": "private"}]
    )

    assert list(iter_history("test-session")) == []


def test_tool_arguments_are_searchable():
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-1",
                "function": {
                    "name": "read_file",
                    "arguments": '{"path":"agent/loop.py"}',
                },
            }
        ],
    }

    entry = list(iter_history("", [message]))[0]

    assert "read_file" in entry.text
    assert "agent/loop.py" in entry.text


def test_message_id_independent_of_key_order():
    first = {"role": "tool", "content": "result"}
    second = {"content": "result", "role": "tool"}

    assert message_id(first) == message_id(second)
    assert message_id(first) != message_id({"role": "tool", "content": "changed"})


def test_corrupted_archive_record_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    path = history_archive.archive_path("test-session")
    path.parent.mkdir(parents=True)
    path.write_text(
        'invalid json\n{"role":"user","content":"valid"}\n',
        encoding="utf-8",
    )

    entries = list(iter_history("test-session"))

    assert len(entries) == 1
    assert entries[0].text == "valid"
