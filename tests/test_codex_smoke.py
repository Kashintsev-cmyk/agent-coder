"""Opt-in real App Server test. Uses ChatGPT quota."""

import asyncio
import os
import shutil
from pathlib import Path

import pytest

from agent_coder.codex import CodexClient


@pytest.mark.skipif(os.getenv("CODEX_SMOKE") != "1", reason="opt-in real Codex")
@pytest.mark.asyncio
async def test_real_read_only(tmp_path: Path) -> None:
    binary = Path(shutil.which("codex") or pytest.fail("codex missing"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    thread = None
    for prompt in (
        "Do not use tools. Reply with exactly BLUE73.",
        "Do not use tools. Repeat your previous answer exactly.",
        "Do not use tools. Write a long essay about clouds.",
    ):
        async with asyncio.timeout(100), CodexClient(workspace, binary) as client:
            print("ChatGPT handshake OK", flush=True)
            proc = client._io.proc
            chunks = []
            status = None
            stop = prompt.startswith("Do not use tools. Write")
            async for event in client.stream(prompt, resume=thread):
                data = event["params"]
                if event["method"] == "item/agentMessage/delta":
                    chunks.append(data["delta"])
                if stop and event["method"] == "turn/started":
                    await client.interrupt()
                if event["method"] == "turn/completed":
                    status = data["turn"]["status"]
            print(
                "resume",
                bool(thread),
                "deltas",
                len(chunks),
                "status",
                status,
                flush=True,
            )
            assert status == ("interrupted" if stop else "completed")
            if not stop:
                assert "".join(chunks).strip() == "BLUE73"
            thread = client.thread_id
            assert thread
        assert proc.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(proc.pid, 0)
        assert proc.stdin.is_closing() and proc.stdout.at_eof() and proc.stderr.at_eof()
        print("process group gone, exit", proc.returncode, flush=True)
    assert not list(workspace.iterdir())
