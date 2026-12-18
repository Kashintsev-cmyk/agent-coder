from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_coder import __main__ as cli
from agent_coder.agent.prompts import volatile_block
from agent_coder.agent.session import Session
from agent_coder.agent.work_state import WorkStateHandle
from agent_coder.config import config
from agent_coder.telegram.handlers import commands


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    # Изолируем каталог сессий: list_all() иначе видит реальные сессии на диске.
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "local-edit.txt").write_text("uncommitted", encoding="utf-8")
    session = Session.new(str(workspace), config.DEFAULT_MODEL_ID, chat_id=123)
    session.add_message({"role": "user", "content": "Старый запрос"})
    session.task_state = {"id": "old-task", "request": "Починить импорт"}
    session.work_state = {
        "findings": ["Один тест прошёл"],
        "done": ["Исправлен путь"],
        "todo": ["Проверить CLI"],
    }
    session.request_count = 12
    session.yolo = True
    session.save()
    return session


def test_fork_persists_context_without_history(source: Session) -> None:
    source_path = config.SESSIONS_DIR / f"{source.id}.json"
    before = source_path.read_bytes()
    child = Session.fork(source.id, chat_id=123)
    assert child is not None
    saved = Session.load(child.id)
    assert saved is not None and saved.id != source.id
    assert saved.workspace == source.workspace and saved.chat_id == source.chat_id
    assert (Path(saved.workspace) / "local-edit.txt").read_text() == "uncommitted"
    assert saved.messages == [] and saved.task_state == {} and saved.read_paths == {}
    assert saved.request_count == 0 and not saved.yolo
    assert source_path.read_bytes() == before
    context = volatile_block(WorkStateHandle(saved.work_state))
    for text in (
        "Починить импорт",
        "Один тест прошёл",
        "Исправлен путь",
        "Проверить CLI",
    ):
        assert text in context
    assert "Старый запрос" not in context
    assert Session.new(source.workspace, source.model).work_state == {}


def test_fork_rejects_unavailable_sources(source: Session) -> None:
    assert Session.fork("../12345678") is None
    assert Session.fork(source.id, chat_id=456) is None
    assert Session.fork(source.id, workspace_allowed=lambda _: False) is None
    source.workspace = str(Path(source.workspace) / "missing")
    source.save()
    assert Session.fork(source.id) is None
    assert [item.id for item in Session.list_all()] == [source.id]


def test_cli_fork_inherits_workspace(source: Session, monkeypatch) -> None:
    monkeypatch.setattr(config, "validate", lambda: None)
    monkeypatch.setattr(
        sys, "argv", ["agent-coder", "--fork", source.id, "--cwd", "/missing"]
    )
    repl = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, "run_repl", repl)
    assert cli.main() == 0
    child = repl.await_args.args[1]
    assert child.id != source.id and child.workspace == source.workspace
    assert child.work_state["todo"] == ["Проверить CLI"]


async def test_telegram_fork_switches_active_session(
    source: Session, monkeypatch
) -> None:
    monkeypatch.setattr(
        commands.executor_state,
        "STATE_PATH",
        config.SESSIONS_DIR / "telegram_executors.json",
    )
    monkeypatch.setattr(
        commands.tg_state, "STATE_PATH", config.SESSIONS_DIR / "telegram_state.json"
    )
    commands.tg_state.set_active_session(123, source.id)
    monkeypatch.setattr(commands, "_workspace_allowed", lambda _: (True, ""))
    message = SimpleNamespace(
        text="/fork", chat=SimpleNamespace(id=123), answer=AsyncMock()
    )
    await commands.cmd_fork(message)
    child_id = commands.tg_state.get_active_session(123)
    assert child_id and child_id != source.id
    child = Session.load(child_id)
    assert child is not None and child.work_state["todo"] == ["Проверить CLI"]
    buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(
        button.callback_data == f"fork:{child_id}" for row in buttons for button in row
    )
    other_chat = SimpleNamespace(
        text=f"/fork {source.id}", chat=SimpleNamespace(id=456), answer=AsyncMock()
    )
    await commands.cmd_fork(other_chat)
    assert commands.tg_state.get_active_session(456) is None
