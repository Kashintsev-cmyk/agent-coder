"""Cross-executor Linux workspace exclusion, including parent death."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder.agent.loop import AgentLoop
from agent_coder.workspace_lock import WorkspaceBusy, acquire, hold

pytestmark = pytest.mark.asyncio


def loop_for(root, work):
    agent = Mock(spec=AgentLoop)
    agent.run = AgentLoop.run.__get__(agent)
    agent.session = SimpleNamespace(workspace=str(root), id="local")
    agent.events = SimpleNamespace(on_error=AsyncMock())
    agent._run_with_timeout = work
    return agent


async def test_alias_timeout_cancel_and_release(tmp_path):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "src"
    sub.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(sub)
    lease = await acquire(tmp_path)
    try:
        start = asyncio.get_running_loop().time()
        with pytest.raises(WorkspaceBusy):
            await acquire(alias, timeout=0.07)
        assert asyncio.get_running_loop().time() - start >= 0.07
        waiter = asyncio.create_task(acquire(sub, timeout=5))
        await asyncio.sleep(0.01)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(WorkspaceBusy):
            await acquire(tmp_path)
    finally:
        lease.release()
        lease.release()
    async with hold(alias) as other:
        assert other.root == tmp_path
        with pytest.raises(RuntimeError):
            lease.command("true")
    with pytest.raises(ValueError):
        await acquire(tmp_path, timeout=float("nan"))


async def test_release_after_exception_and_waiter(tmp_path):
    with pytest.raises(ValueError):
        async with hold(tmp_path):
            waiter = asyncio.create_task(acquire(tmp_path, timeout=2))
            await asyncio.sleep(0.02)
            raise ValueError
    (await waiter).release()
    (await acquire(tmp_path)).release()


async def test_interprocess_contention_and_crash(tmp_path):
    script = """
import asyncio, sys
from pathlib import Path
from agent_coder.workspace_lock import acquire
lease=asyncio.run(acquire(Path(sys.argv[1])))
print("locked",flush=True)
input()
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(tmp_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stdout
        assert await asyncio.wait_for(proc.stdout.readline(), 5) == b"locked\n"
        with pytest.raises(WorkspaceBusy):
            await acquire(tmp_path)
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
    (await acquire(tmp_path)).release()
