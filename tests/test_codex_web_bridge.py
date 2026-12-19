"""Regression tests for the local Web-to-Telegram control plane."""

import asyncio
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent_coder.codex.local_rpc import (
    MAX_REQUEST,
    LocalServer,
    RpcError,
    call,
)
from agent_coder.telegram import codex_bridge, codex_runtime
from agent_coder.web_auth import csrf_token, issue_session
from agent_coder.workspace_lock import WorkspaceBusy, acquire


@pytest.mark.asyncio
async def test_socket_peer_permissions_and_single_listener(tmp_path):
    tmp_path.chmod(0o700)
    # pytest-xdist's worker/temp prefixes can exceed AF_UNIX's path limit.
    socket_dir = Path(tempfile.mkdtemp(prefix="ac-rpc-"))
    socket_dir.chmod(0o700)
    path = socket_dir / "rpc.sock"
    server = LocalServer(path, AsyncMock(return_value={"ok": True}))
    await server.start()
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert await call(path, {"op": "test"}) == {"ok": True}
        with pytest.raises(RpcError, match="already active"):
            await LocalServer(path, server.dispatch).start()
        with pytest.raises(RpcError, match="too large"):
            await call(path, {"payload": "x" * MAX_REQUEST})
        assert await call(path, {"op": "test"}) == {"ok": True}
        path.chmod(0o666)
        with pytest.raises(RpcError, match="Unsafe"):
            await call(path, {})
    finally:
        await server.close()
    assert not path.exists()
    socket_dir.rmdir()


@pytest.mark.asyncio
async def test_bridge_rechecks_owner_and_csrf(tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_SESSION_SECRET", "test-secret")
    monkeypatch.setattr(codex_bridge.config, "TELEGRAM_USER_ID", 123)
    monkeypatch.setattr(codex_bridge.config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(codex_runtime, "available", lambda: True)
    bridge = codex_bridge.Bridge()
    action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(bridge, "action", action)

    token = issue_session("test-secret", 123)
    foreign = issue_session("test-secret", 456)
    with pytest.raises(RpcError):
        await bridge.dispatch({"op": "sessions"})
    with pytest.raises(RpcError):
        await bridge.dispatch({"op": "sessions", "cookie": foreign})
    with pytest.raises(RpcError, match="CSRF"):
        await bridge.dispatch({"op": "write", "cookie": token})
    action.assert_not_awaited()

    assert await bridge.dispatch({"op": "sessions", "cookie": token}) == {"ok": True}
    assert await bridge.dispatch(
        {"op": "write", "cookie": token, "csrf": csrf_token("test-secret", token)}
    ) == {"ok": True}
    assert action.await_count == 2


@pytest.mark.asyncio
async def test_linked_worktree_lock_cross_process(tmp_path):
    repo = tmp_path / "repo"
    linked = tmp_path / "linked"
    repo.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
        )

    git("init", "-q")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--allow-empty",
        "-qm",
        "base",
    )
    git("worktree", "add", "--detach", str(linked))
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from pathlib import Path; "
        "from agent_coder.workspace_lock import acquire\n"
        "async def main():\n"
        " lease=await acquire(Path(sys.argv[1]))\n"
        " print('locked', flush=True)\n"
        " try: await asyncio.to_thread(sys.stdin.readline)\n"
        " finally: lease.release()\n"
        "asyncio.run(main())",
        str(repo),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 10) == b"locked\n"
        with pytest.raises(WorkspaceBusy):
            await acquire(linked)
    finally:
        child.stdin.close()
        await asyncio.wait_for(child.wait(), 10)
    lease = await acquire(linked)
    lease.release()


@pytest.mark.asyncio
async def test_confirmation_is_single_use(tmp_path, monkeypatch):
    from agent_coder.telegram import git_operations

    monkeypatch.setattr(codex_bridge.config, "SESSIONS_DIR", tmp_path)
    bridge = codex_bridge.Bridge()
    session = git_operations.Selection("agent", "test-session", tmp_path)
    monkeypatch.setattr(bridge, "idle", lambda *_args: None)
    monkeypatch.setattr(bridge, "selection", AsyncMock(return_value=session))
    monkeypatch.setattr(
        git_operations, "run_operation", AsyncMock(return_value=("digest", "preview"))
    )
    monkeypatch.setattr(git_operations, "check_target", lambda *_args: None)
    preview = await bridge.preview(
        codex_runtime, 123, "test-session", {"kind": "commit", "args": ["message"]}
    )
    # Admission constructs a job synchronously; capture it without running Git.
    admitted = []
    monkeypatch.setattr(
        bridge, "new_job", lambda *args: admitted.append(args) or {"task_id": "cx:test"}
    )
    assert await bridge.confirm(codex_runtime, 123, preview["token"]) == {
        "task_id": "cx:test"
    }
    assert len(admitted) == 1
    with pytest.raises(RpcError, match="expired"):
        await bridge.confirm(codex_runtime, 123, preview["token"])


@pytest.mark.asyncio
async def test_job_reasoning_is_separate_from_output():
    job = codex_bridge.Job(
        id="cx:reasoning",
        session_id="session-a",
        kind="task",
    )

    job.update_output("Initial answer")
    await job.emit_reasoning("Public summary")
    job.update_output("Final answer")

    # Streaming snapshots intentionally withhold the last token.
    assert job.output == "Final "

    # Completed tasks publish the full sanitized answer.
    job.output = codex_bridge.public_text("Final answer")
    assert job.output == "Final answer"
    assert job.sequence == 1
    assert list(job.events) == [
        {
            "id": 1,
            "type": "reasoning",
            "text": "Public summary",
        }
    ]


@pytest.mark.asyncio
async def test_job_reasoning_masks_secret(monkeypatch):
    secret = "test-secret-value-123456789"
    monkeypatch.setenv("OPENAI_API_KEY", secret)

    job = codex_bridge.Job(
        id="cx:secret-test",
        session_id="session-a",
        kind="task",
    )

    await job.emit_reasoning("Secret: " + secret)

    assert len(job.events) == 1
    assert secret not in job.events[0]["text"]
    assert job.output == ""
