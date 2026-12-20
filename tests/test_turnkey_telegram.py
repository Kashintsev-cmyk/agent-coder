"""Telegram-обёртка «под ключ»: переключатель, маршрут через ядро, кнопки."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_coder import task_pipeline as tp
from agent_coder import turnkey as core
from agent_coder.telegram.handlers import turnkey


def _message(chat: int = 1) -> SimpleNamespace:
    answers: list[str] = []

    async def answer(text: str, **_: object) -> None:
        answers.append(text)

    return SimpleNamespace(
        chat=SimpleNamespace(id=chat), message_id=7, answer=answer, answers=answers
    )


def test_enabled_by_default_and_switchable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(turnkey.TURNKEY_ENV, raising=False)
    turnkey._enabled.clear()
    assert turnkey.enabled(1)
    monkeypatch.setenv(turnkey.TURNKEY_ENV, "0")
    assert not turnkey.enabled(1)
    turnkey._enabled[1] = False
    assert asyncio.run(turnkey.maybe_start(None, _message(), "задача")) is False  # type: ignore[arg-type]
    turnkey._enabled.clear()


def test_excluded_project_runs_normally(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "futures_3.0"
    project.mkdir()
    turnkey._enabled[1] = True
    monkeypatch.setenv(tp.EXCLUDED_ENV, "futures_3.0")
    monkeypatch.setattr(turnkey.executor_state, "get_project", lambda chat: project)
    monkeypatch.setattr(core, "commits_ahead", lambda path: 0)
    msg = _message()

    async def scenario() -> bool:
        result = await turnkey.maybe_start(None, msg, "сделай в отдельной копии")  # type: ignore[arg-type]
        await asyncio.sleep(0)
        return result

    assert asyncio.run(scenario()) is False
    assert "исключён" in msg.answers[0]
    turnkey._enabled.clear()


def test_keyboard_from_core_reply() -> None:
    reply = core.Reply(
        "x",
        "fix-1",
        [core.Button("📤 Опубликовать", "publish"), core.Button("🗑", "drop")],
    )
    markup = turnkey.keyboard(reply)
    assert markup is not None
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "tk:publish:fix-1",
        "tk:drop:fix-1",
    ]
    assert turnkey.keyboard(core.Reply("без кнопок")) is None
    offer = core.push_offer(Path("/b/app"), 0, 1)
    assert offer is not None
    push = turnkey.keyboard(offer)
    assert push is not None and push.inline_keyboard[0][0].callback_data == "tk:push:-"


def test_text_tasks_go_through_turnkey_first() -> None:
    import agent_coder.telegram.handlers.task as task_mod

    tree = ast.parse(Path(task_mod.__file__).read_text(encoding="utf-8"))
    handler = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_task"
    )
    assert "maybe_start" in ast.unparse(
        handler.body[0]
    ) or "maybe_start" in ast.unparse(handler.body[1])


def test_adapter_never_pushes_or_merges_itself() -> None:
    code = Path(turnkey.__file__).read_text(encoding="utf-8").split('"""', 2)[2]
    for forbidden in ("push_operation", "gh pr merge", "merge --", "systemctl"):
        assert forbidden not in code


def test_commands_never_start_turnkey() -> None:
    turnkey._enabled[1] = True
    for text in ("/stage", "/commit под ключ", " /push"):
        assert asyncio.run(turnkey.maybe_start(None, _message(), text)) is False  # type: ignore[arg-type]
    turnkey._enabled.clear()


def test_dev_project_runs_in_place_and_offers_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "dev"
    project.mkdir()
    turnkey._enabled[1] = True
    monkeypatch.setattr(turnkey.executor_state, "get_project", lambda chat: project)
    monkeypatch.setattr(core, "commits_ahead", lambda path: 0)
    offered: list[Path] = []

    async def offer(bot: object, chat: int, path: Path, before: int) -> None:
        offered.append(path)

    monkeypatch.setattr(turnkey, "_offer_push_after", offer)

    async def scenario() -> bool:
        result = await turnkey.maybe_start(None, _message(), "исправь ошибку")  # type: ignore[arg-type]
        await asyncio.sleep(0)
        return result

    assert asyncio.run(scenario()) is False
    assert offered == [project.resolve()]
    turnkey._enabled.clear()
