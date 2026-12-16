"""Private display history and redacted snapshots, independent of the CLI."""

import stat

import pytest

from agent_coder.codex.history import (
    DISPLAY_TURNS,
    History,
    public_text,
    stream_snapshot,
)


def test_snapshot_does_not_publish_partial_token(monkeypatch):
    for name in (
        "WEB_SESSION_SECRET",
        "TELEGRAM_TOKEN",
        "OPENAI_API_KEY",
        "ROUTERAI_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    token = "sk-" + "x" * 24
    for length in range(1, len(token) + 1):
        assert stream_snapshot("Result: " + token[:length]) == "Result: "
    assert stream_snapshot("Result: " + token + " ") == "Result: sk-<hidden> "
    assert stream_snapshot("Bearer\n" + "x" * 12) == "Bearer\n"
    assert stream_snapshot("Bearer\n" + "x" * 12 + " ") == "Bearer\n<hidden> "
    monkeypatch.setenv("WEB_SESSION_SECRET", "abc def ghi")
    assert stream_snapshot("normal text ") == ""
    assert public_text("secret abc def ghi") == "secret <hidden>"


def test_private_key_not_in_snapshot():
    key = "-----BEGIN PRIVATE KEY-----\n" + "samplepayload\n"
    assert "samplepayload" not in stream_snapshot(key)
    assert "samplepayload" not in public_text(key + "-----END PRIVATE KEY-----")


def test_history_restart_scope_idempotence_and_redaction(tmp_path):
    path = tmp_path / "private" / "display.sqlite3"
    store = History(path)
    token = "sk-" + "x" * 24
    store.record("1", "profile-a", "sid", "request-1", "prompt", token)
    store.record("1", "profile-a", "sid", "request-1", "duplicate", "duplicate")
    store.record("1", "profile-b", "sid", "request-1", "other profile", "answer")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert token.encode() not in path.read_bytes()
    reopened = History(path)
    assert reopened.read("1", "profile-a", "sid") == [
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "sk-<hidden>"},
    ]
    assert reopened.read("1", "profile-b", "sid")[0]["content"] == "other profile"
    assert reopened.read("2", "profile-a", "sid") == []
    assert reopened.read("1", "profile-a", "other") == []
    assert reopened.read("1", "profile-a", "sid", "request-1") == []


def test_history_is_bounded_and_rejects_symlink(tmp_path):
    path = tmp_path / "private" / "display.sqlite3"
    store = History(path)
    for i in range(DISPLAY_TURNS + 3):
        store.record("1", "default", "sid", str(i), str(i), "reply")
    messages = store.read("1", "default", "sid")
    assert len(messages) == DISPLAY_TURNS * 2
    assert messages[0]["content"] == "3"
    assert messages[-2]["content"] == str(DISPLAY_TURNS + 2)
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        store.read("1", "default", "sid")
    other = tmp_path / "foreign"
    other.write_text("do not touch")
    path.unlink()
    path.symlink_to(other)
    with pytest.raises(OSError):
        store.read("1", "default", "sid")
    assert other.read_text() == "do not touch"


@pytest.mark.asyncio
async def test_active_web_job_can_be_recovered(tmp_path, monkeypatch):
    import asyncio
    from contextlib import suppress

    from agent_coder.telegram import codex_bridge

    for name in (
        "WEB_SESSION_SECRET",
        "TELEGRAM_TOKEN",
        "OPENAI_API_KEY",
        "ROUTERAI_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(codex_bridge.config, "SESSIONS_DIR", tmp_path)
    bridge = codex_bridge.Bridge()
    job = codex_bridge.Job("cx:task", "cx:session", "task")
    job.task = asyncio.create_task(asyncio.sleep(60))
    bridge.jobs[job.id] = job
    try:
        assert bridge.active_job("cx:session") is job
        assert bridge.active_job("cx:other") is None
        job.update_output("visible sk-" + "x" * 24)
        assert job.output == "visible "
        job.update_output("visible sk-" + "x" * 24 + " ")
        assert job.output == "visible sk-<hidden> "
        job.status = "complete"
        assert bridge.active_job("cx:session") is None
    finally:
        job.task.cancel()
        with suppress(asyncio.CancelledError):
            await job.task
