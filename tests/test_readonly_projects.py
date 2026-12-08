from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_coder.agent import loop as loop_module
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session
from agent_coder.telegram.handlers import commands
from agent_coder.tools.list_files import _execute_result as list_files
from agent_coder.tools.read_file import _execute_result as read_file
from agent_coder.tools.read_files import _execute_result as read_files
from agent_coder.tools.registry import ToolContext, ToolStatus
from agent_coder.tools.search import _execute_result as search


def test_bots_projects_are_discovered_and_outside_symlinks_are_excluded(
    tmp_path, monkeypatch
):
    peer = tmp_path / "new-project"
    peer.mkdir()
    agent_coder_project = tmp_path / "agent-coder"
    agent_coder_project.mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not exposed", encoding="utf-8")
    (tmp_path / "outside-link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(loop_module, "bots_dir", lambda: tmp_path)

    projects = loop_module._readonly_projects({"manual": "/manual/project"})

    assert projects["new-project"] == str(peer.resolve())
    assert projects["agent-coder"] == str(agent_coder_project.resolve())
    assert projects["manual"] == "/manual/project"
    assert "outside-link" not in projects


@pytest.fixture
def projects(tmp_path):
    main = tmp_path / "main"
    peer = tmp_path / "peer"
    main.mkdir()
    peer.mkdir()
    (peer / "module.py").write_text("MARKER = 'from peer'\n", encoding="utf-8")
    return main, peer


@pytest.fixture
def ctx(projects):
    main, peer = projects
    return ToolContext(
        workspace=str(main),
        mode=Mode.ACT,
        readonly_projects={"peer": str(peer)},
    )


@pytest.mark.asyncio
async def test_read_file_from_readonly_project(ctx):
    result = await read_file({"path": "@peer/module.py"}, ctx)
    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    assert "@peer/module.py" in result.output
    assert "from peer" in result.output


@pytest.mark.asyncio
async def test_read_files_from_readonly_project(ctx):
    result = await read_files({"paths": ["@peer/module.py"]}, ctx)
    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    assert "from peer" in result.output


@pytest.mark.asyncio
async def test_list_files_from_readonly_project(ctx):
    result = await list_files({"path": "@peer"}, ctx)
    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    assert "@peer/module.py" in result.output


@pytest.mark.asyncio
async def test_search_readonly_project(ctx):
    result = await search(
        {"query": "MARKER", "path": "@peer"},
        ctx,
    )
    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    assert "@peer/module.py" in result.output
    assert "MARKER" in result.output


@pytest.mark.asyncio
async def test_readonly_path_traversal_is_rejected(ctx):
    result = await read_file({"path": "@peer/../main/module.py"}, ctx)
    assert result.status == ToolStatus.ERROR
    assert "за пределы" in result.output


@pytest.mark.asyncio
async def test_readonly_project_is_rejected_in_scoped_audit(projects):
    main, peer = projects
    ctx = ToolContext(
        workspace=str(main),
        mode=Mode.PLAN,
        audit_scopes=["src/"],
        readonly_projects={"peer": str(peer)},
    )
    result = await read_file({"path": "@peer/module.py"}, ctx)
    assert result.status == ToolStatus.ERROR


@pytest.mark.asyncio
async def test_telegram_command_adds_and_removes_readonly_project(
    monkeypatch, projects
):
    main, peer = projects
    session = Session.new(
        workspace=str(main),
        model="test",
        mode=Mode.ACT,
    )
    saved = []
    session.save = lambda: saved.append(True)
    monkeypatch.setattr(commands, "_get_active_session", lambda _chat_id: session)
    monkeypatch.setattr(commands, "_workspace_allowed", lambda _path: (True, ""))

    message = MagicMock()
    message.chat.id = 123
    message.answer = AsyncMock()

    message.text = f"/readproject add peer {peer}"
    await commands.cmd_readproject(message)
    assert session.readonly_projects == {"peer": str(peer)}
    assert saved

    saved.clear()
    message.text = "/readproject remove peer"
    await commands.cmd_readproject(message)
    assert session.readonly_projects == {}
    assert saved
