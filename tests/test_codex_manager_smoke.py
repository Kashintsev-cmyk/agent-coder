"""Opt-in real Codex thread persistence across manager lifetimes."""

import asyncio
import os
import shutil
from pathlib import Path

import pytest

from agent_coder.codex import CodexSessionManager
from agent_coder.codex.models import OwnerRef, TaskStatus
from agent_coder.workspace_lock import acquire


@pytest.mark.skipif(os.getenv("CODEX_SMOKE") != "1", reason="opt-in real Codex")
@pytest.mark.asyncio
async def test_real_manager_resume(tmp_path: Path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    owner = OwnerRef("cli", "smoke", "local")
    binary = Path(shutil.which("codex") or pytest.fail("codex missing"))
    state = tmp_path / "db"
    previous = None
    sid = ""
    for index, prompt in enumerate(
        (
            "Do not use tools. Reply with exactly LIME42.",
            "Do not use tools. Repeat your previous answer exactly.",
        )
    ):
        async with (
            asyncio.timeout(100),
            CodexSessionManager(state, binary, [workspace]) as manager,
        ):
            if not sid:
                sid = (await manager.create_session(owner, workspace)).id
            handle = await manager.submit(owner, sid, prompt, request_id=str(index))
            chunks = [
                e["params"]["delta"]
                async for e in handle.events()
                if e["method"] == "item/agentMessage/delta"
            ]
            task = await handle.wait()
            assert task.status == TaskStatus.COMPLETED
            assert task.thread_id and task.turn_id
            assert "".join(chunks).strip() == "LIME42"
            if previous:
                assert (
                    previous.thread_id == task.thread_id
                    and previous.turn_id != task.turn_id
                )
            previous = task
            print("manager resume", bool(index), "deltas", len(chunks), task.status)
        (await acquire(workspace)).release()
    assert not list(workspace.iterdir())
