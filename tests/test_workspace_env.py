import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder.codex.client import CodexClient
from agent_coder.codex.protocol import check_thread, policy, sandbox_policy
from agent_coder.codex.transport import CodexError, Transport
from agent_coder.shell_runner import clean_env, run_shell
from agent_coder.workspace_env import (
    network_allowed,
    project_uv_env,
    project_write_roots,
)
from agent_coder.workspace_lock import hold


def test_network_exact_workspace(tmp_path, monkeypatch):
    a = tmp_path / "a"
    b = tmp_path / "ab"
    a.mkdir()
    b.mkdir()
    (a / "nested").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(a, target_is_directory=True)
    monkeypatch.delenv("TELEGRAM_CODEX_NETWORK_WORKSPACES", raising=False)
    assert network_allowed(a, True)
    assert not network_allowed(a, False)
    assert not network_allowed(alias, True)
    monkeypatch.setenv("TELEGRAM_CODEX_NETWORK_WORKSPACES", str(tmp_path))
    assert not network_allowed(a, True)
    monkeypatch.setenv(
        "TELEGRAM_CODEX_NETWORK_WORKSPACES", os.pathsep.join((str(a), str(b)))
    )
    assert network_allowed(a, True)
    assert network_allowed(b, True)
    assert not network_allowed(a, False)
    assert not network_allowed(a / "nested", True)
    assert not network_allowed(alias, True)
    monkeypatch.setenv("TELEGRAM_CODEX_NETWORK_WORKSPACES", str(alias))
    assert not network_allowed(a, True)


def test_write_roots_default_to_project_roots(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    selected = projects / "selected"
    monkeypatch.setenv("TELEGRAM_CODEX_WRITE_WORKSPACES", "")
    assert project_write_roots([projects]) == {projects}
    monkeypatch.setenv("TELEGRAM_CODEX_WRITE_WORKSPACES", str(selected))
    assert project_write_roots([projects]) == {selected}


def test_uv_cache_is_local(tmp_path):
    env = project_uv_env(tmp_path)
    assert env == {
        "UV_CACHE_DIR": str(tmp_path / ".cache" / "uv"),
        "UV_LINK_MODE": "copy",
    }
    assert not (tmp_path / ".cache").exists()


@pytest.mark.parametrize("name", [".cache", ".cache/uv"])
def test_uv_cache_symlinks_rejected(tmp_path, name):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Unsafe"):
        project_uv_env(tmp_path)


def test_protocol_network_is_explicit(tmp_path):
    result = {
        **policy(tmp_path),
        "modelProvider": "openai",
        "thread": {"id": "thread"},
        "sandbox": sandbox_policy(True, True),
        "runtimeWorkspaceRoots": [str(tmp_path)],
    }
    assert check_thread(result, tmp_path, True, True) == "thread"
    with pytest.raises(CodexError):
        check_thread(result, tmp_path, True)
    result["sandbox"]["writableRoots"] = ["/"]
    with pytest.raises(CodexError):
        check_thread(result, tmp_path, True, True)
    result["sandbox"] = sandbox_policy(True)
    with pytest.raises(CodexError):
        check_thread(result, tmp_path, True, True)
    result["sandbox"] = sandbox_policy(False, True)
    assert result["sandbox"]["networkAccess"] is False
    assert check_thread(result, tmp_path, False, True) == "thread"
    result["sandbox"]["networkAccess"] = True
    with pytest.raises(CodexError):
        check_thread(result, tmp_path, False, True)


@pytest.mark.parametrize("write, enabled", [(False, True), (True, False), (True, True)])
async def test_client_turn_network_policy(tmp_path, monkeypatch, write, enabled):
    monkeypatch.setenv(
        "TELEGRAM_CODEX_NETWORK_WORKSPACES", str(tmp_path) if enabled else ""
    )
    binary = Path(sys.executable)
    transport = Transport(tmp_path, binary, write=write)
    assert transport.network is (write and enabled)
    client = CodexClient(tmp_path, binary, write=write)
    # No app server, API calls, network or external processes.
    client._reader = asyncio.current_task()
    client._call = AsyncMock(
        side_effect=[
            {
                **policy(tmp_path),
                "modelProvider": "openai",
                "thread": {"id": "thread"},
                "sandbox": sandbox_policy(write, write and enabled),
            },
            {"turn": {"id": "turn"}},
        ]
    )
    client._events.put_nowait(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "thread",
                "turn": {"id": "turn", "status": "completed"},
            },
        }
    )
    events = [event async for event in client.stream("test")]
    assert len(events) == 1
    method, args = client._call.call_args.args
    assert method == "turn/start"
    assert args["summary"] == "concise"
    assert args["sandboxPolicy"] == sandbox_policy(write, write and enabled)


@pytest.mark.parametrize("write, enabled", [(False, True), (True, False), (True, True)])
async def test_transport_start_options(tmp_path, monkeypatch, write, enabled):
    from agent_coder.codex import transport as module

    monkeypatch.setenv(
        "TELEGRAM_CODEX_NETWORK_WORKSPACES", str(tmp_path) if enabled else ""
    )
    monkeypatch.setenv("TELEGRAM_TOKEN", "never-in-child")
    stream = asyncio.StreamReader()
    stream.feed_eof()
    spawn = AsyncMock(return_value=SimpleNamespace(stderr=stream))
    monkeypatch.setattr(module, "spawn", spawn)
    lease = SimpleNamespace(checked_cwd=lambda path: path)
    transport = Transport(tmp_path, Path(sys.executable), write=write)
    await transport.start(lease)
    await transport._stderr
    args = spawn.call_args.args
    env = spawn.call_args.kwargs["env"]
    assert "TELEGRAM_TOKEN" not in env
    if write:
        assert f"sandbox_workspace_write.network_access={str(enabled).lower()}" in args
        assert "sandbox_workspace_write.writable_roots=[]" in args
        assert env["UV_CACHE_DIR"] == str(tmp_path / ".cache" / "uv")
        assert env["UV_PYTHON_DOWNLOADS"] == "never"
        assert any(
            a.startswith("shell_environment_policy.set.UV_CACHE_DIR=") for a in args
        )
    else:
        assert not any(
            a.startswith("sandbox_workspace_write.network_access=") for a in args
        )
        assert "UV_CACHE_DIR" not in env


async def test_agent_shell_local_cache(tmp_path):
    async with hold(tmp_path):
        result = await run_shell(
            'printf "%s" "$UV_CACHE_DIR"', cwd=tmp_path, env=clean_env()
        )
    assert result.returncode == 0
    assert result.stdout == str(tmp_path / ".cache" / "uv")


def test_bootstrap_uv_cache_defaults(tmp_path, monkeypatch):
    from agent_coder import scaffold

    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    run = Mock()
    monkeypatch.setattr(scaffold.subprocess, "run", run)
    scaffold._run(tmp_path, ["uv", "lock"], 5)
    assert run.call_args.kwargs["env"]["UV_CACHE_DIR"] == str(
        tmp_path / ".cache" / "uv"
    )
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "operator-cache"))
    scaffold._run(tmp_path, ["uv", "lock"], 5)
    assert run.call_args.kwargs["env"]["UV_CACHE_DIR"] == str(
        tmp_path / "operator-cache"
    )
