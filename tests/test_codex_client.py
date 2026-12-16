import asyncio
import os
from pathlib import Path

import pytest

from agent_coder.codex import CodexClient, CodexError

pytestmark = pytest.mark.asyncio


@pytest.fixture
def binary(tmp_path, monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "TELEGRAM_TOKEN",
        "ROUTERAI_API_KEY",
    ):
        monkeypatch.setenv(name, "fake")
    target = tmp_path / "codex"
    target.write_bytes(
        Path(__file__)
        .with_name("fixtures")
        .joinpath("codex/fake_app_server.py")
        .read_bytes()
    )
    target.chmod(0o700)
    return target


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        ("ok", "completed"),
        ("resume", "completed"),
        ("wait", "interrupted"),
        ("failed", "failed"),
    ],
)
async def test_stream(tmp_path, binary, mode, status):
    workspace = tmp_path / mode
    workspace.mkdir()
    async with asyncio.timeout(5), CodexClient(workspace, binary) as client:
        assert client.user_agent == "fake"
        assert client._io.stderr_bytes == 250000
        proc = client._io.proc
        received = []
        async for event in client.stream(
            "hello", resume="t" if mode == "resume" else None
        ):
            received.append(event)
            if mode == "wait":
                await client.interrupt()
        assert received[0]["params"]["delta"] == "hi"
        assert received[-1]["params"]["turn"]["status"] == status
    assert proc.returncode == 0


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("bad", "Invalid"),
        ("rpc", "-32602"),
        ("key", "ChatGPT"),
        ("unsafe", "permissions"),
        ("eof", "EOF"),
    ],
)
async def test_errors(tmp_path, binary, mode, error):
    workspace = tmp_path / mode
    workspace.mkdir()
    client = CodexClient(workspace, binary)
    with pytest.raises(CodexError, match=error) as exc:
        async with asyncio.timeout(5), client:
            async for _ in client.stream("hello"):
                pytest.fail("unexpected event")
    assert "sensitive" not in str(exc.value)
    assert client._io.proc is None
    await client.close()


async def test_lock_and_cancellation(tmp_path, binary):
    workspace = tmp_path / "wait"
    workspace.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(workspace)
    ready = asyncio.Event()
    client = CodexClient(workspace, binary)

    async def work():
        async with client:
            async for _ in client.stream("hello"):
                ready.set()

    async with asyncio.timeout(6):
        task = asyncio.create_task(work())
        await ready.wait()
        with pytest.raises(CodexError, match="lock"):
            async with CodexClient(alias, binary):
                pytest.fail("concurrent connection")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._io.proc is None
        async with CodexClient(workspace, binary):
            pass


async def test_hung_process_and_worktree_lock(tmp_path, binary):
    workspace = tmp_path / "hang"
    workspace.mkdir()
    (workspace / ".git").mkdir()
    subdir = workspace / "src"
    subdir.mkdir()
    async with asyncio.timeout(7), CodexClient(workspace, binary) as client:
        proc = client._io.proc
        with pytest.raises(CodexError, match="lock"):
            async with CodexClient(subdir, binary):
                pytest.fail("overlapping worktree")
    assert proc.returncode == -9
    async with CodexClient(subdir, binary):
        pass


def assert_closed(client, proc):
    assert proc.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(proc.pid, 0)
    assert proc.stdin.is_closing() and proc.stdout.at_eof() and proc.stderr.at_eof()
    assert client._reader.done() and client._io._stderr.done()
    assert client._io.proc is None and client._io._lock is None
    assert not client._pending


async def test_child_survives_leader(tmp_path, binary):
    workspace = tmp_path / "child"
    workspace.mkdir()
    async with asyncio.timeout(10):
        async with CodexClient(workspace, binary) as client:
            proc = client._io.proc
            pid_file = workspace / "child.pid"
            while not pid_file.exists() or not pid_file.read_text():
                await asyncio.sleep(0.01)
            child = int(pid_file.read_text())
            assert os.getpgid(child) == proc.pid
            proc.stdin.close()
            assert await proc.wait() == 0
            with pytest.raises(ProcessLookupError):
                os.kill(child, 0)
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
        assert_closed(client, proc)


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_interrupt_exception(tmp_path, binary, monkeypatch, error):
    async def broken_interrupt():
        raise error()

    client = CodexClient(tmp_path, binary)
    monkeypatch.setattr(client, "interrupt", broken_interrupt)
    with pytest.raises(error):
        async with client:
            proc = client._io.proc
    assert_closed(client, proc)
    with pytest.raises(error):
        await client.close()
    assert_closed(client, proc)
    await client._io.close()


async def test_repeated_cancel_and_close(tmp_path, binary, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def interrupt():
        entered.set()
        await release.wait()

    async with asyncio.timeout(5), CodexClient(tmp_path, binary) as client:
        proc = client._io.proc
        monkeypatch.setattr(client, "interrupt", interrupt)
        waiter = asyncio.create_task(client.close())
        await entered.wait()
        other = asyncio.create_task(client.close())
        for _ in range(3):
            waiter.cancel()
            await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await other
        await client.close()
        assert_closed(client, proc)


@pytest.mark.parametrize("mode", ["allow", "pending"])
async def test_native(tmp_path, binary, mode):
    work = tmp_path / mode
    work.mkdir()
    ready = asyncio.Event()

    async def ask(op):
        assert "/bin/pwd" in op
        ready.set()
        if mode == "pending":
            await asyncio.Event().wait()
        return True

    client = CodexClient(work, binary, write=True, approve=ask)

    async def run():
        async with client:
            async for _ in client.stream("hello", resume="t"):
                pass

    async with asyncio.timeout(6):
        job = asyncio.create_task(run())
        await ready.wait()
        if mode == "pending":
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            assert client.terminal_status == "interrupted"
        else:
            await job
            assert client.terminal_status == "completed"
        assert not client._decisions and client._io.proc is None
