"""Cross-executor Linux workspace exclusion, including parent death."""

import asyncio
import os
import shlex
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_coder.agent.loop import AgentLoop, LoopResult
from agent_coder.codex import CodexClient, CodexError
from agent_coder.codex.models import OwnerRef
from agent_coder.codex.store import SessionStore
from agent_coder.shell_runner import run_shell
from agent_coder.workspace_lock import WorkspaceBusy, acquire, hold

pytestmark = pytest.mark.asyncio


def loop_for(root, work):
    agent = Mock(spec=AgentLoop)
    agent.run = AgentLoop.run.__get__(agent)
    agent.session = SimpleNamespace(workspace=str(root), id="local")
    agent.events = SimpleNamespace(on_error=AsyncMock())
    agent._run_with_timeout = work
    return agent


@pytest.fixture
def binary(tmp_path):
    path = tmp_path / "fake"
    path.write_bytes(
        Path(__file__)
        .with_name("fixtures")
        .joinpath("codex/fake_app_server.py")
        .read_bytes()
    )
    path.chmod(0o700)
    return path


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


async def test_shared_profiles_and_executors(tmp_path, binary):
    root = tmp_path / "project"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    owner = OwnerRef("cli", "one", "scope")
    async with SessionStore(tmp_path / "db.sqlite") as db:
        a, b = [
            await db.create_session(
                owner, root, workspace_key="project", profile_id=profile
            )
            for profile in ("default", "team")
        ]
    assert a.profile_id != b.profile_id
    work = AsyncMock(return_value=LoopResult(completed=True))
    agent = loop_for(b.workspace, work)
    async with CodexClient(a.workspace, binary):
        with pytest.raises(CodexError, match="lock"):
            async with CodexClient(b.workspace, binary):
                pytest.fail()
        assert "занята" in (await agent.run("busy")).error_message
        work.assert_not_awaited()
        async with hold(other):
            pass
    assert (await agent.run("ready")).completed


async def test_agent_blocks_codex_until_cancel(tmp_path, binary):
    started = asyncio.Event()

    async def work(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(loop_for(tmp_path, work).run("hold"))
    await asyncio.wait_for(started.wait(), 3)
    try:
        with pytest.raises(CodexError, match="lock"):
            async with CodexClient(tmp_path, binary):
                pytest.fail()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with CodexClient(tmp_path, binary):
        pass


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


async def test_crashed_codex_owner_with_live_child(tmp_path, binary):
    root = tmp_path / "child"
    root.mkdir()
    script = """
import asyncio, os, signal, sys
from pathlib import Path
from agent_coder.codex import CodexClient

def parent(pid):
    stat=Path(f"/proc/{pid}/stat").read_text()
    return int(stat.rpartition(")")[2].split()[1])

async def main():
    root=Path(sys.argv[1])
    async with CodexClient(root,Path(sys.argv[2])):
        while not (root/"child.pid").exists() or not (root/"child.pid").read_text():
            await asyncio.sleep(0.01)
        # child -> app-server -> supervisor, which owns the inherited lease.
        # Freeze it so cleanup cannot outrun the assertions in the test.
        supervisor=parent(parent(int((root/"child.pid").read_text())))
        (root/"supervisor.pid").write_text(str(supervisor))
        os.kill(supervisor,signal.SIGSTOP)
        os._exit(47)
asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(root), str(binary)
    )
    assert await asyncio.wait_for(proc.wait(), 10) == 47
    child = int((root / "child.pid").read_text())
    supervisor = int((root / "supervisor.pid").read_text())
    try:
        os.kill(child, 0)
        work = AsyncMock()
        assert "занята" in (await loop_for(root, work).run("busy")).error_message
        work.assert_not_awaited()
    finally:
        os.kill(supervisor, signal.SIGCONT)
    # The child ignores SIGTERM: the lease is released only once it is reaped.
    lease = await acquire(root, timeout=10)
    try:
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
    finally:
        lease.release()


@pytest.mark.parametrize("cancel", [False, True])
async def test_agent_detached_child_retains_lock(tmp_path, binary, cancel):
    # A descendant drops stdio, starts a new session and retains no inherited FD.
    script = """import os,time
os.setsid()
os.closerange(0,1024)
open('ready','w').close()
end=time.monotonic()+10
while not os.path.exists('finish') and time.monotonic()<end:
    time.sleep(.02)
"""

    async def work(*args, **kwargs):
        cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
        result = await run_shell(cmd if cancel else cmd + " &", cwd=tmp_path)
        assert result.returncode == 0
        return LoopResult(completed=True)

    task = asyncio.create_task(loop_for(tmp_path, work).run("background"))
    try:
        async with asyncio.timeout(4):
            while not (tmp_path / "ready").exists():
                await asyncio.sleep(0.01)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task).completed
        with pytest.raises(CodexError, match="lock"):
            async with CodexClient(tmp_path, binary):
                pytest.fail()
    finally:
        (tmp_path / "finish").touch()
        await asyncio.gather(task, return_exceptions=True)
    (await acquire(tmp_path, timeout=3)).release()
