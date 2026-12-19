"""Tests for persistent Codex display history revisions."""

import sqlite3
from contextlib import closing

from agent_coder.codex.history import DISPLAY_TURNS, History


def test_empty_revision_is_stable(tmp_path):
    path = tmp_path / "private" / "history.sqlite3"
    store = History(path)

    revision = store.revision("1", "default", "sid")

    assert len(revision) == 64
    assert History(path).revision("1", "default", "sid") == revision


def test_revision_changes_after_record(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")

    before = store.revision("1", "default", "sid")
    store.record("1", "default", "sid", "r1", "prompt", "answer")
    after = store.revision("1", "default", "sid")

    assert before != after
    assert store.revision("1", "default", "sid") == after


def test_duplicate_request_preserves_revision(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")

    store.record("1", "default", "sid", "r1", "prompt", "answer")
    before = store.revision("1", "default", "sid")

    store.record("1", "default", "sid", "r1", "duplicate", "duplicate")

    assert store.revision("1", "default", "sid") == before


def test_revision_scope_isolation(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")
    before = store.revision("1", "default", "sid")

    store.record("2", "default", "sid", "r1", "other owner", "answer")
    store.record("1", "other", "sid", "r1", "other profile", "answer")
    store.record("1", "default", "other", "r1", "other session", "answer")

    assert store.revision("1", "default", "sid") == before


def test_revision_detects_visible_row_deletion(tmp_path):
    path = tmp_path / "private" / "history.sqlite3"
    store = History(path)

    for i in range(3):
        store.record("1", "default", "sid", str(i), str(i), "answer")

    before = store.revision("1", "default", "sid")

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM turns WHERE request_id=?", ("0",))

    assert store.revision("1", "default", "sid") != before


def test_revision_ignores_nonvisible_row_deletion(tmp_path):
    path = tmp_path / "private" / "history.sqlite3"
    store = History(path)

    for i in range(DISPLAY_TURNS + 2):
        store.record("1", "default", "sid", str(i), str(i), "answer")

    before = store.revision("1", "default", "sid")

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM turns WHERE request_id=?", ("0",))

    assert store.revision("1", "default", "sid") == before


def test_revision_changes_when_display_window_advances(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")

    for i in range(DISPLAY_TURNS):
        store.record("1", "default", "sid", str(i), str(i), "answer")

    before = store.revision("1", "default", "sid")

    store.record("1", "default", "sid", "new", "new prompt", "new answer")

    assert store.revision("1", "default", "sid") != before
    assert len(store.read("1", "default", "sid")) == DISPLAY_TURNS * 2


def test_read_with_revision_matches_history(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")
    store.record("1", "default", "sid", "r1", "prompt", "answer")

    messages, revision = store.read_with_revision("1", "default", "sid")

    assert messages == store.read("1", "default", "sid")
    assert revision == store.revision("1", "default", "sid")


def test_excluded_request_preserves_full_revision(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")

    store.record("1", "default", "sid", "r1", "first", "answer")
    store.record("1", "default", "sid", "r2", "active", "reply")

    messages, revision = store.read_with_revision("1", "default", "sid", "r2")

    assert messages == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
    ]

    assert revision == store.revision("1", "default", "sid")


def test_read_with_revision_survives_concurrent_write(tmp_path, monkeypatch):
    path = tmp_path / "private" / "history.sqlite3"
    store = History(path)

    store.record("1", "default", "sid", "r1", "first", "answer")

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"

    before = store.revision("1", "default", "sid")
    original = store._revision

    def revision_then_write(db, owner, profile, sid):
        revision = original(db, owner, profile, sid)

        store.record(owner, profile, sid, "r2", "concurrent", "new answer")

        return revision

    with monkeypatch.context() as patch:
        patch.setattr(store, "_revision", revision_then_write)

        messages, revision = store.read_with_revision("1", "default", "sid")

    assert revision == before

    assert messages == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
    ]

    latest, latest_revision = store.read_with_revision("1", "default", "sid")

    assert latest_revision != before
    assert len(latest) == 4
    assert latest[-1]["content"] == "new answer"


def test_identical_messages_have_distinct_request_ids(tmp_path):
    store = History(tmp_path / "private" / "history.sqlite3")

    for request_id in ("r1", "r2"):
        store.record("1", "default", "sid", request_id, "same prompt", "same answer")

    messages, revision = store.read_with_revision(
        "1", "default", "sid", include_ids=True
    )

    assert [m["request_id"] for m in messages] == ["r1", "r1", "r2", "r2"]

    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]

    assert revision == store.revision("1", "default", "sid")
    assert all("request_id" not in m for m in store.read("1", "default", "sid"))
