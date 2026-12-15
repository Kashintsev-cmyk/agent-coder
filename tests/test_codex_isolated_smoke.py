"""Opt-in real CLI checks with an empty home. No inference or login."""

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from agent_coder.codex.protocol import check_thread, policy
from agent_coder.codex.transport import Transport


@pytest.mark.skipif(
    os.getenv("CODEX_ISOLATED_SMOKE") != "1", reason="opt-in local Codex sandbox"
)
@pytest.mark.parametrize("write", [False, True])
async def test_isolated(tmp_path, monkeypatch, write):
    binary = Path(shutil.which("codex") or pytest.fail("codex missing"))
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
        base = Path(temp)
        home = base / "home"
        home.mkdir(mode=0o700)
        work = base / "workspace"
        work.mkdir()
        (work / "link").symlink_to(base)
        monkeypatch.setenv("HOME", str(home))
        io = Transport(work, binary, home, write)

        async def rpc(method, params, key):
            await io.send({"id": key, "method": method, "params": params})
            while True:
                msg = await io.receive()
                if msg.get("id") == key:
                    assert "result" in msg
                    return msg["result"]

        async with asyncio.timeout(30):
            await io.start()
            proc = io.proc
            try:
                await rpc(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": "agent_coder_telegram",
                            "version": "0.1.0",
                        }
                    },
                    1,
                )
                await io.send({"method": "initialized"})
                account = await rpc("account/read", {"refreshToken": False}, 2)
                assert account.get("account") is None
                mode = "workspace-write" if write else "read-only"
                thread = await rpc(
                    "thread/start",
                    {**policy(work), "sandbox": mode, "ephemeral": True},
                    3,
                )
                assert check_thread(thread, work, write)
            finally:
                await io.close()
            assert proc.returncode is not None
            with pytest.raises(ProcessLookupError):
                os.killpg(proc.pid, 0)
        run = subprocess.run(
            [
                binary,
                "sandbox",
                "-c",
                f'sandbox_mode="{mode}"',
                "-c",
                "sandbox_workspace_write.exclude_slash_tmp=true",
                "-c",
                "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "--",
                "/bin/sh",
                "-c",
                "echo started; touch inside; touch ../outside; touch link/escape",
            ],
            cwd=work,
            env={
                "HOME": str(home),
                "CODEX_HOME": str(home),
                "PATH": os.environ["PATH"],
            },
            capture_output=True,
            timeout=20,
        )
        assert b"started" in run.stdout
        assert (work / "inside").exists() == write
        assert not (base / "outside").exists() and not (base / "escape").exists()
