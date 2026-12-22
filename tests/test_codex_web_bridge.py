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
@pytest.mark.parametrize(
    ("executor", "kind", "args"),
    [
        ("agent", "worktree", ["review-copy", "feature/review"]),
        ("agent", "push", []),
        ("codex", "push", []),
    ],
)
async def test_confirmation_is_single_use(tmp_path, monkeypatch, executor, kind, args):
    from agent_coder.telegram import git_operations

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(codex_bridge.config, "SESSIONS_DIR", tmp_path)
    bridge = codex_bridge.Bridge()
    session = git_operations.Selection(executor, "test-session", tmp_path)
    monkeypatch.setattr(bridge, "idle", lambda *_args: None)
    monkeypatch.setattr(bridge, "selection", AsyncMock(return_value=session))
    monkeypatch.setattr(
        git_operations, "run_operation", AsyncMock(return_value=("digest", "preview"))
    )
    monkeypatch.setattr(git_operations, "check_target", lambda *_args: None)
    sid = "cx:test-session" if executor == "codex" else "test-session"
    preview = await bridge.preview(
        codex_runtime, 123, sid, {"kind": kind, "args": args}
    )
    git_operations.run_operation.assert_awaited_once()
    assert "expected" not in git_operations.run_operation.await_args.kwargs
    # Admission constructs a job synchronously; capture it without running Git.
    admitted = []
    monkeypatch.setattr(
        bridge, "new_job", lambda *args: admitted.append(args) or {"task_id": "cx:test"}
    )
    assert await bridge.confirm(codex_runtime, 123, preview["token"]) == {
        "task_id": "cx:test"
    }
    assert len(admitted) == 1
    assert admitted[0][1:3] == (sid, kind)
    with pytest.raises(RpcError, match="expired"):
        await bridge.confirm(codex_runtime, 123, preview["token"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stage", "commit"])
async def test_manual_git_mutations_are_rejected(tmp_path, monkeypatch, kind):
    from agent_coder.telegram.git_operations import check_target

    monkeypatch.setattr(codex_bridge.config, "SESSIONS_DIR", tmp_path)
    bridge = codex_bridge.Bridge()
    with pytest.raises(RpcError, match="Invalid project operation"):
        await bridge.preview(
            codex_runtime, 123, "test-session", {"kind": kind, "args": []}
        )
    with pytest.raises(ValueError, match="Операция недоступна"):
        check_target(None, kind, [])


@pytest.mark.asyncio
async def test_job_reasoning_is_separate_from_output(tmp_path, monkeypatch):
    from agent_coder.tasks.journal import TaskJournal

    secret = "test-secret-value-123456789"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    journal = TaskJournal(tmp_path / "state.sqlite3")
    owner = ("telegram", "1", "1")
    await journal.create("task", owner, "codex", "session", "request")
    await journal.update_output("task", owner, "Initial answer")
    await journal.append(
        "task", owner, "reasoning", {"text": "Public summary " + secret}
    )
    await journal.set_status("task", owner, "complete", output="Final answer")
    row = await journal.read("task", owner)
    assert row["output"] == "Final answer"
    assert len([event for event in row["events"] if event["type"] == "reasoning"]) == 1
    assert secret not in repr(row)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model, effort, inherited, next_effort",
    [
        ("gpt-5", "low", True, None),
        ("gpt-5", "medium", False, None),
        (None, None, False, None),
        ("gpt-5", "low", True, "medium"),
    ],
)
async def test_session_json_effective_model_settings(
    tmp_path, model, effort, inherited, next_effort
):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent_coder.codex.model_settings import ModelSettings

    effective = ModelSettings(model, effort)
    override = None if inherited else effective
    next_settings = ModelSettings(model, next_effort) if next_effort else None

    session = SimpleNamespace(
        id="session-a",
        owner="owner-a",
        workspace=tmp_path,
        created_at=datetime.now(UTC),
        profile_id="default",
        status=SimpleNamespace(value="ready"),
        revision=7,
        model_settings=override,
        next_model_settings=next_settings,
    )

    mgr = SimpleNamespace(
        model="legacy-model",
        effective_model_settings=AsyncMock(return_value=effective),
        writing=Mock(return_value=False),
        can_write=Mock(return_value=False),
    )

    bridge = codex_bridge.Bridge()
    result = await bridge.session_json(mgr, session)

    assert result["model"] == (model or "CLI")
    assert result["reasoning_effort"] == effort
    assert result["revision"] == 7
    assert result["effective_model_settings"] == {"model": model, "effort": effort}
    assert result["model_inherited"] is inherited
    assert result["model_settings"] == (
        None if inherited else {"model": model, "effort": effort}
    )
    assert result["next_model_settings"] == (
        {"model": model, "effort": next_effort} if next_effort else None
    )

    mgr.effective_model_settings.assert_awaited_once_with(session.owner, session)


@pytest.mark.asyncio
async def test_model_api_owner_and_csrf(monkeypatch, tmp_path):
    monkeypatch.setenv("WEB_SESSION_SECRET", "test-secret")
    monkeypatch.setattr(codex_bridge.config, "TELEGRAM_USER_ID", 123)
    monkeypatch.setattr(codex_bridge.config, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(codex_runtime, "available", lambda: True)

    bridge = codex_bridge.Bridge()
    action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(bridge, "action", action)

    token = issue_session("test-secret", 123)
    foreign = issue_session("test-secret", 456)

    for op in ("models", "settings"):
        with pytest.raises(RpcError):
            await bridge.dispatch({"op": op})
        with pytest.raises(RpcError):
            await bridge.dispatch({"op": op, "cookie": foreign})

    with pytest.raises(RpcError, match="CSRF"):
        await bridge.dispatch({"op": "settings", "cookie": token})

    action.assert_not_awaited()

    assert await bridge.dispatch({"op": "models", "cookie": token}) == {"ok": True}

    assert await bridge.dispatch(
        {
            "op": "settings",
            "cookie": token,
            "csrf": csrf_token("test-secret", token),
        }
    ) == {"ok": True}

    assert action.await_count == 2


@pytest.mark.asyncio
async def test_model_catalog_serialization(monkeypatch):
    from types import SimpleNamespace

    from agent_coder.codex.model_settings import Catalog, ModelChoice

    catalog = Catalog(
        (ModelChoice("model-a", ("low", "high"), "low", True),),
        True,
    )
    mgr = SimpleNamespace(
        profile="default",
        read_models=AsyncMock(return_value=catalog),
    )
    monkeypatch.setattr(codex_runtime, "manager", lambda: mgr)
    monkeypatch.setattr(codex_runtime, "owner", lambda user: user)

    result = await codex_bridge.Bridge().action(codex_runtime, 123, "models", {})

    assert result == {
        "profile": "default",
        "live": True,
        "choices": [
            {
                "model": "model-a",
                "efforts": ["low", "high"],
                "default_effort": "low",
                "is_default": True,
            }
        ],
    }
    mgr.read_models.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["inherit", "auto", "set", "once"])
async def test_web_model_settings_dispatch(monkeypatch, action):
    from types import SimpleNamespace

    from agent_coder.codex.model_settings import ModelSettings

    session = SimpleNamespace(id="sid", profile_id="default")
    mgr = SimpleNamespace(
        profile="default",
        set_model_settings=AsyncMock(),
        set_next_effort=AsyncMock(),
        get_session=AsyncMock(return_value=session),
    )
    monkeypatch.setattr(codex_runtime, "manager", lambda: mgr)
    monkeypatch.setattr(codex_runtime, "owner", lambda user: user)

    bridge = codex_bridge.Bridge()
    monkeypatch.setattr(bridge, "idle", lambda *_: None)
    monkeypatch.setattr(bridge, "codex_session", AsyncMock(return_value=session))
    monkeypatch.setattr(bridge, "session_json", AsyncMock(return_value={"ok": True}))

    data = {
        "session_id": "cx:sid",
        "profile": "default",
        "action": action,
        "model": "model-a",
        "effort": "low",
        "expected_revision": 7,
        "expected_settings": {
            "model": "model-a",
            "effort": "high",
        },
    }

    assert await bridge.action(codex_runtime, 123, "settings", data) == {"ok": True}

    if action == "once":
        mgr.set_next_effort.assert_awaited_once_with(
            123,
            "sid",
            "low",
            profile="default",
            expected_revision=7,
            expected_settings=ModelSettings("model-a", "high"),
        )
        mgr.set_model_settings.assert_not_awaited()
    else:
        expected = {
            "inherit": None,
            "auto": ModelSettings(),
            "set": ModelSettings("model-a", "low"),
        }[action]
        mgr.set_model_settings.assert_awaited_once_with(
            123,
            expected,
            profile="default",
            session_id="sid",
            expected_revision=7,
            expected_settings=ModelSettings("model-a", "high"),
        )
        mgr.set_next_effort.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "profile",
        "action",
        "model",
        "effort",
        "busy",
        "missing_revision",
        "negative_revision",
        "boolean_revision",
        "string_revision",
        "missing_settings",
        "invalid_settings",
        "incomplete_settings",
        "invalid_snapshot_model",
    ],
)
async def test_web_model_settings_rejected(monkeypatch, case):
    from types import SimpleNamespace

    session = SimpleNamespace(id="sid", profile_id="default")
    mgr = SimpleNamespace(
        profile="default",
        set_model_settings=AsyncMock(),
        set_next_effort=AsyncMock(),
    )
    monkeypatch.setattr(codex_runtime, "manager", lambda: mgr)
    monkeypatch.setattr(codex_runtime, "owner", lambda user: user)

    bridge = codex_bridge.Bridge()

    def idle(*_):
        if case == "busy":
            raise RpcError("Task active", 409)

    monkeypatch.setattr(bridge, "idle", idle)
    monkeypatch.setattr(bridge, "codex_session", AsyncMock(return_value=session))

    data = {
        "session_id": "cx:sid",
        "profile": "default",
        "action": "set",
        "model": "model-a",
        "effort": "low",
        "expected_revision": 7,
        "expected_settings": {
            "model": "model-a",
            "effort": "high",
        },
    }

    if case in {"profile", "action", "model", "effort"}:
        data[case] = {
            "profile": "other",
            "action": "unknown",
            "model": "bad model",
            "effort": "bad effort",
        }[case]
    elif case == "missing_revision":
        data.pop("expected_revision")
    elif case == "negative_revision":
        data["expected_revision"] = -1
    elif case == "boolean_revision":
        data["expected_revision"] = True
    elif case == "string_revision":
        data["expected_revision"] = "7"
    elif case == "missing_settings":
        data.pop("expected_settings")
    elif case == "invalid_settings":
        data["expected_settings"] = []
    elif case == "incomplete_settings":
        data["expected_settings"] = {"model": "model-a"}
    elif case == "invalid_snapshot_model":
        data["expected_settings"]["model"] = "bad model"

    with pytest.raises((RpcError, ValueError)):
        await bridge.action(codex_runtime, 123, "settings", data)

    mgr.set_model_settings.assert_not_awaited()
    mgr.set_next_effort.assert_not_awaited()
