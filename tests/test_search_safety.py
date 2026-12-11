"""Тесты безопасности search: path внутри workspace."""

from __future__ import annotations

import pytest

from agent_coder.agent.prompts import Mode
from agent_coder.tools.registry import ToolContext
from agent_coder.tools.search import _execute


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(workspace=str(tmp_path), mode=Mode.ACT, yolo=False)


@pytest.mark.asyncio
async def test_search_timeout_is_reported(ctx, monkeypatch) -> None:
    import asyncio

    import agent_coder.tools.search as module

    class Process:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(1)

        def kill(self):
            pass

        async def wait(self):
            return None

    async def create_process(*args, **kwargs):
        return Process()

    monkeypatch.setattr(module.shutil, "which", lambda _: "/usr/bin/rg")
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(module, "TIMEOUT_SEC", 0.001)
    result = await module._execute_result({"query": "x"}, ctx)
    assert result.status.name == "ERROR"
    assert "таймаут" in result.output


@pytest.mark.asyncio
async def test_path_outside_workspace_rejected(ctx):
    result = await _execute({"query": "x", "path": "/etc"}, ctx)
    assert "вне workspace" in result


@pytest.mark.asyncio
async def test_path_traversal_rejected(ctx):
    result = await _execute({"query": "x", "path": "../../etc"}, ctx)
    assert "вне workspace" in result


@pytest.mark.asyncio
async def test_path_inside_workspace_ok(ctx, tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    result = await _execute({"query": "hello", "path": "."}, ctx)
    assert "вне workspace" not in result


@pytest.mark.asyncio
async def test_files_only_rejects_symlink_outside_workspace(ctx, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside.txt")
    outside.write_text("unique secret", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside)
    result = await _execute(
        {"query": "unique", "path": "link.txt", "files_only": True}, ctx
    )
    assert "вне" in result


@pytest.mark.asyncio
async def test_search_skips_versioned_venv_and_egg_info_caches(ctx, tmp_path):
    skipped = [".venv312/lib.py", "build.egg-info/PKG-INFO"]
    for rel in skipped:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("UNIQUE_MARKER", encoding="utf-8")
    (tmp_path / "src.py").write_text("UNIQUE_MARKER", encoding="utf-8")

    result = await _execute({"query": "UNIQUE_MARKER"}, ctx)

    assert "src.py" in result
    assert ".venv312" not in result
    assert "egg-info" not in result


@pytest.mark.asyncio
async def test_files_only_returns_paths(ctx, tmp_path):
    (tmp_path / "a.txt").write_text("hello secret content\n")
    result = await _execute({"query": "hello", "files_only": True}, ctx)
    assert "a.txt" in result
    assert "secret content" not in result
