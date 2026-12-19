"""Режим «под ключ» в Telegram: включение, маршрутизация и кнопки отчёта."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_coder import task_pipeline as tp
from agent_coder.telegram.handlers import turnkey

PREPARED = tp.Prepared(
    source=Path("/b/app"), clone=Path("/b/app--fix-1218000000"),
    branch="agent/fix-1218000000", slug="fix-1218000000",
)  # fmt: skip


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
    msg = _message()
    assert asyncio.run(turnkey.maybe_start(None, msg, "задача")) is False  # type: ignore[arg-type]
    turnkey._enabled.clear()


def test_excluded_project_runs_normally(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "futures_3.0"
    project.mkdir()
    turnkey._enabled[1] = True
    monkeypatch.setenv(tp.EXCLUDED_ENV, "futures_3.0")
    monkeypatch.setattr(turnkey.executor_state, "get_project", lambda chat: project)
    msg = _message()
    assert asyncio.run(turnkey.maybe_start(None, msg, "сделай под ключ")) is False  # type: ignore[arg-type]
    assert "исключён" in msg.answers[0]
    turnkey._enabled.clear()


def test_report_buttons() -> None:
    ok = turnkey.report_keyboard(PREPARED, True).inline_keyboard[0]
    assert [b.callback_data for b in ok] == [
        "tk:publish:fix-1218000000",
        "tk:drop:fix-1218000000",
    ]
    bad = turnkey.report_keyboard(PREPARED, False).inline_keyboard[0]
    assert [b.callback_data for b in bad] == ["tk:drop:fix-1218000000"]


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


def test_turnkey_never_pushes_or_merges() -> None:
    code = Path(turnkey.__file__).read_text(encoding="utf-8").split('"""', 2)[2]
    for forbidden in ("push_operation", "gh pr merge", "merge --", "systemctl"):
        assert forbidden not in code


def test_report_is_short_on_success() -> None:
    raw = "pytest: ok\npytest: exit 0\n........ [100%]\n8 passed in 0.01s"
    text = turnkey.report_text(PREPARED, True, raw)
    assert "Тесты: 8 прошли" in text
    assert "exit 0" not in text and "[100%]" not in text


def test_questions_go_to_project_tasks_to_copy() -> None:
    assert turnkey.is_question("посмотри незакоммиченные файлы")
    assert turnkey.is_question("Почему падает CI?")
    assert turnkey.is_question("какие службы запущены")
    assert not turnkey.is_question("исправь ошибки в calc.py")
    assert not turnkey.is_question("посмотри и исправь падающий тест")
    assert not turnkey.is_question("добавь раздел в README")


def test_snapshot_ignores_git_and_caches(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x")
    for skipped in (".git/HEAD", ".venv/bin/python", "pkg/__pycache__/m.pyc"):
        path = tmp_path / skipped
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("y")
    assert set(turnkey.snapshot(tmp_path)) == {"a.py"}


def test_merge_requires_button_and_never_force() -> None:
    code = Path(turnkey.__file__).read_text(encoding="utf-8")
    assert '"merge"' in code and "merge_pull_request" in code
    pipeline = Path(tp.__file__).read_text(encoding="utf-8")
    assert "--force" not in pipeline and "--admin" not in pipeline
    assert '"--ff-only"' in pipeline


def test_copy_only_on_explicit_request() -> None:
    assert turnkey.wants_copy("исправь calc.py под ключ")
    assert turnkey.wants_copy("сделай в отдельной копии")
    assert turnkey.wants_copy("Добавь раздел, через pull request")
    assert not turnkey.wants_copy("исправь calc.py")
    assert not turnkey.wants_copy("закоммить изменения")


def test_commands_never_start_turnkey(monkeypatch: pytest.MonkeyPatch) -> None:
    turnkey._enabled[1] = True
    msg = _message()
    for text in ("/stage", "/commit под ключ", " /push"):
        assert asyncio.run(turnkey.maybe_start(None, msg, text)) is False  # type: ignore[arg-type]
    turnkey._enabled.clear()


def test_auto_mode_by_project_state(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_coder.isolated_tests as it

    monkeypatch.setattr(it, "_services_map", lambda: {"prod": ["prod-bot"]})
    assert turnkey.is_production(Path("/b/prod"))
    assert not turnkey.is_production(Path("/b/dev"))
    assert not turnkey.is_production(Path("/b/prod--copy"))
    monkeypatch.setattr(it, "_services_map", lambda: None)
    assert not turnkey.is_production(Path("/b/prod"))
    assert turnkey.direct_request("поправь опечатку прямо в проекте")
    assert not turnkey.direct_request("поправь опечатку")


def test_dev_project_runs_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "dev"
    project.mkdir()
    turnkey._enabled[1] = True
    monkeypatch.setattr(turnkey.executor_state, "get_project", lambda chat: project)
    monkeypatch.setattr(turnkey, "is_production", lambda path: False)
    monkeypatch.setattr(turnkey, "commits_ahead", lambda path: 0)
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
