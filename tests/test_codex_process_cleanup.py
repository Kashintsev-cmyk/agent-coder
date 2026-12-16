"""Codex cancellation and descendant cleanup regressions (Linux)."""

import asyncio
import sys
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder.codex.transport import Transport
from agent_coder.telegram import codex_runtime as rt
from agent_coder.workspace_lock import WorkspaceBusy, acquire, spawn

# This child creates another session, ignores SIGTERM, and does not keep
# App Server stdout/stderr open. The supervisor must still reap it.
CHILD = (
    "import os,signal,time; from pathlib import Path; "
    "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
    "Path('child.pid').write_text(str(os.getpid())); time.sleep(120)"
)
APP = (
    "import subprocess,sys,time; "
    "subprocess.Popen([sys.executable,'-c',"
    + repr(CHILD)
    + "],start_new_session=True,stdin=subprocess.DEVNULL,"
    "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
)


async def child_pid(workspace):
    marker = workspace / "child.pid"
    async with asyncio.timeout(5):
        while not marker.is_file() or not marker.stat().st_size:
            await asyncio.sleep(0.05)
    return int(marker.read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", ["sys.stdin.read()", "time.sleep(120)"])
async def test_transport_stops_detached_descendants(tmp_path, wait):
    (tmp_path / ".git").mkdir()
    binary = tmp_path / "fake-codex"
    binary.write_text(f"#!{sys.executable}\n" + APP + wait + "\n")
    binary.chmod(0o700)
    transport = Transport(tmp_path, binary)
    await transport.start()
    try:
        pid = await child_pid(tmp_path)
        with pytest.raises(WorkspaceBusy):
            await acquire(tmp_path)
    finally:
        await transport.close()
    assert not Path(f"/proc/{pid}").exists()
    lease = await acquire(tmp_path)
    lease.release()


@pytest.mark.asyncio
async def test_managed_launcher_killed(tmp_path):
    (tmp_path / ".git").mkdir()
    lease = await acquire(tmp_path)
    proc = None
    try:
        proc = await spawn(
            sys.executable,
            "-c",
            APP + "time.sleep(120)",
            lease=lease,
            managed=True,
            cwd=tmp_path,
        )
        pid = await child_pid(tmp_path)
        proc.kill()
        await asyncio.wait_for(proc.wait(), 5)
    finally:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            await asyncio.wait_for(proc.wait(), 5)
        lease.release()
    # The subreaper still holds the inherited flock until the child is reaped.
    lease = await acquire(tmp_path, timeout=5)
    lease.release()
    assert not Path(f"/proc/{pid}").exists()


@pytest.mark.asyncio
async def test_managed_parent_killed(tmp_path):
    (tmp_path / ".git").mkdir()
    script = """
import asyncio
import sys
from pathlib import Path
from agent_coder.workspace_lock import acquire, spawn

async def main():
    path = Path(sys.argv[1])
    lease = await acquire(path)
    await spawn(sys.executable, "-c", sys.argv[2], lease=lease, managed=True, cwd=path)
    await asyncio.sleep(120)

asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(tmp_path), APP + "time.sleep(120)"
    )
    try:
        pid = await child_pid(tmp_path)
        with pytest.raises(WorkspaceBusy):
            await acquire(tmp_path)
    finally:
        if proc.returncode is None:
            proc.kill()
        await asyncio.wait_for(proc.wait(), 5)
    lease = await acquire(tmp_path, timeout=5)
    lease.release()
    assert not Path(f"/proc/{pid}").exists()


@pytest.mark.asyncio
async def test_cancel_prefers_selected_and_respects_owner(monkeypatch):
    identity = object()
    cancel = AsyncMock()
    monkeypatch.setattr(rt, "owner", lambda chat: identity)
    monkeypatch.setattr(rt, "manager", lambda: SimpleNamespace(cancel=cancel))
    monkeypatch.setattr(rt.executor_state, "get_codex_session", lambda chat: "selected")
    monkeypatch.setattr(
        rt,
        "_active",
        {(1, "other"): "task-a", (1, "selected"): "task-b", (2, "foreign"): "task-c"},
    )
    monkeypatch.setattr(rt, "_admitting", {})
    assert await rt.cancel(1)
    cancel.assert_awaited_once_with(identity, "task-b")
    cancel.reset_mock()
    assert await rt.cancel(1, "task-a")
    cancel.assert_awaited_once_with(identity, "task-a")
    cancel.reset_mock()
    assert not await rt.cancel(1, "task-c")
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_admission_cleans_manager_task(monkeypatch):
    identity = object()
    started = asyncio.Event()
    release = asyncio.Event()

    async def submit(*args, **kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(id="admitted-task")

    cancel = AsyncMock()
    monkeypatch.setattr(rt, "owner", lambda chat: identity)
    monkeypatch.setattr(
        rt, "manager", lambda: SimpleNamespace(submit=submit, cancel=cancel)
    )
    monkeypatch.setattr(rt.executor_state, "get_codex_session", lambda chat: "selected")
    monkeypatch.setattr(rt, "_active", {})
    monkeypatch.setattr(rt, "_admitting", {})
    monkeypatch.setattr(rt, "_busy", set())
    runner = asyncio.create_task(
        rt.execute(1, "prompt", "request", session_id="selected")
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert await rt.cancel(1)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner, 5)
        cancel.assert_awaited_once_with(identity, "admitted-task")
        assert not rt._active and not rt._admitting and not rt._busy
    finally:
        release.set()
        if not runner.done():
            runner.cancel()
            with suppress(asyncio.CancelledError):
                await runner
