"""Ядро «под ключ»: маршрут, цикл проверок и кнопки — общие для всех интерфейсов."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_coder import task_pipeline as tp
from agent_coder import turnkey as core

PREPARED = tp.Prepared(
    source=Path("/b/app"), clone=Path("/b/app--fix-1218000000"),
    branch="agent/fix-1218000000", slug="fix-1218000000", task="исправь",
)  # fmt: skip


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "_tasks", {})
    monkeypatch.setattr(core, "_done", {})
    monkeypatch.setattr(tp, "save_tasks", lambda tasks: None)
    monkeypatch.setattr(tp, "load_tasks", lambda: {})
    monkeypatch.delenv(core.TURNKEY_ENV, raising=False)
    monkeypatch.delenv(tp.EXCLUDED_ENV, raising=False)


class _Ui:
    def __init__(self) -> None:
        self.lines: list[str] = []

    async def status(self, text: str) -> None:
        self.lines.append(text)


def test_route_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dev = tmp_path / "dev"
    assert core.route("исправь ошибку", dev).mode == "direct"
    assert core.route("исправь ошибку под ключ", dev).mode == "direct"
    assert core.route("исправь в отдельной копии", dev).mode == "copy"
    assert core.route("почему падает CI?", dev).mode == "direct"
    assert core.route("/commit под ключ", dev).mode == "direct"
    assert core.route("исправь под ключ", tmp_path / "app--x").mode == "direct"
    core._tasks[PREPARED.slug] = PREPARED
    follow = core.route("ещё поправь тест", PREPARED.clone)
    assert follow.mode == "followup" and follow.prepared == PREPARED
    monkeypatch.setenv(tp.EXCLUDED_ENV, "dev")
    excluded = core.route("исправь в отдельной копии", dev)
    assert excluded.mode == "direct" and "исключён" in excluded.notice
    monkeypatch.setenv(core.TURNKEY_ENV, "0")
    assert core.route("исправь в отдельной копии", tmp_path / "other").mode == "direct"


def test_markers() -> None:
    assert core.wants_copy("Добавь раздел, через pull request")
    assert not core.wants_copy("закоммить изменения")
    assert not core.wants_copy("исправь под ключ")
    assert core.is_question("посмотри незакоммиченные файлы")
    assert not core.is_question("посмотри и исправь падающий тест")


def _pipeline(
    monkeypatch: pytest.MonkeyPatch, checks: list[bool], commits: list[bool]
) -> list[str]:
    async def prepare(source: Path, task: str) -> tp.Prepared:
        return PREPARED

    async def setup(prepared: tp.Prepared) -> str:
        return "окружение готово"

    async def verify(prepared: tp.Prepared) -> tuple[bool, str]:
        ok = checks.pop(0)
        return ok, "8 passed" if ok else "FAILED test_x"

    async def has_new(prepared: tp.Prepared) -> bool:
        return commits.pop(0)

    counter = iter(range(100))
    monkeypatch.setattr(tp, "prepare", prepare)
    monkeypatch.setattr(tp, "setup", setup)
    monkeypatch.setattr(tp, "verify", verify)
    monkeypatch.setattr(core, "has_new_commits", has_new)
    monkeypatch.setattr(core, "snapshot", lambda clone: {"n": (next(counter), 0)})
    prompts: list[str] = []
    return prompts


def _open_turn(prompts: list[str], opened: list[bool]) -> core.OpenTurn:
    async def open_turn(prepared: tp.Prepared, new: bool) -> core.Turn:
        opened.append(new)

        async def turn(prompt: str, attempt: int) -> None:
            prompts.append(prompt)

        return turn

    return open_turn


def test_run_fixes_until_green(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _pipeline(monkeypatch, checks=[False, True], commits=[True])
    opened: list[bool] = []
    ui = _Ui()
    reply = asyncio.run(
        core.run("исправь", core.Route("copy"), source=PREPARED.source, ui=ui,
                 open_turn=_open_turn(prompts, opened))
    )  # fmt: skip
    assert opened == [True] and core._tasks[PREPARED.slug] == PREPARED
    assert prompts[0].endswith(core.TURNKEY_HINT)
    assert prompts[1].startswith(core.FIX_PROMPT) and "FAILED test_x" in prompts[1]
    assert "Тесты: 8 прошли" in reply.text
    assert [b.action for b in reply.buttons] == ["publish", "drop"]
    assert any("попытка 1" in line for line in ui.lines)


def test_run_gives_up_after_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _pipeline(monkeypatch, checks=[False] * 4, commits=[True])
    reply = asyncio.run(
        core.run("исправь", core.Route("copy"), source=PREPARED.source, ui=_Ui(),
                 open_turn=_open_turn(prompts, []))
    )  # fmt: skip
    assert len(prompts) == tp.MAX_FIX_ATTEMPTS + 1
    assert [b.action for b in reply.buttons] == ["drop"]


def test_answer_without_changes_drops_new_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    _pipeline(monkeypatch, checks=[], commits=[False])
    monkeypatch.setattr(core, "snapshot", lambda clone: {})
    dropped: list[tp.Prepared] = []
    monkeypatch.setattr(core, "discard", dropped.append)
    reply = asyncio.run(
        core.run("исправь", core.Route("copy"), source=PREPARED.source, ui=_Ui(),
                 open_turn=_open_turn([], []))
    )  # fmt: skip
    assert reply.text == core.NO_CHANGES and dropped == [PREPARED]


def test_followup_keeps_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _pipeline(monkeypatch, checks=[True], commits=[True])
    opened: list[bool] = []
    reply = asyncio.run(
        core.run("ещё", core.Route("followup", PREPARED), source=PREPARED.source,
                 ui=_Ui(), open_turn=_open_turn(prompts, opened))
    )  # fmt: skip
    assert opened == [False] and reply.slug == PREPARED.slug


def test_actions_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    core._tasks[PREPARED.slug] = PREPARED

    async def publish(prepared: tp.Prepared) -> str:
        return "review готов"

    async def push(prepared: tp.Prepared) -> str:
        return "https://github.com/o/r"

    async def open_pr(prepared: tp.Prepared, url: str) -> str:
        return "https://github.com/o/r/pull/1"

    async def merge(prepared: tp.Prepared) -> str:
        return "https://github.com/o/r/pull/1"

    restarted: list[str] = []
    monkeypatch.setattr(tp, "publish_review", publish)
    monkeypatch.setattr(tp, "push_review", push)
    monkeypatch.setattr(tp, "open_pull_request", open_pr)
    monkeypatch.setattr(tp, "merge_pull_request", merge)
    monkeypatch.setattr(core, "discard", lambda p: core._tasks.pop(p.slug, None))
    monkeypatch.setattr(tp, "update_project", lambda source: "abc123")
    monkeypatch.setattr(tp, "project_services", lambda source: ["app-bot"])
    monkeypatch.setattr(tp, "restart_service", restarted.append)

    slug = PREPARED.slug
    assert [b.action for b in asyncio.run(core.act(slug, "publish")).buttons] == [
        "merge"
    ]
    assert [b.action for b in asyncio.run(core.act(slug, "merge")).buttons] == [
        "update"
    ]
    assert [b.action for b in asyncio.run(core.act(slug, "update")).buttons] == [
        "restart.0"
    ]
    assert "перезапущена" in asyncio.run(core.act(slug, "restart.0")).text
    assert restarted == ["app-bot"]
    with pytest.raises(ValueError):
        asyncio.run(core.act(slug, "restart.5"))
    with pytest.raises(LookupError):
        asyncio.run(core.act("nope", "publish"))


def test_publish_without_github_keeps_local_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core._tasks[PREPARED.slug] = PREPARED

    async def publish(prepared: tp.Prepared) -> str:
        return "review готов"

    async def push(prepared: tp.Prepared) -> str:
        raise RuntimeError("нет origin")

    monkeypatch.setattr(tp, "publish_review", publish)
    monkeypatch.setattr(tp, "push_review", push)
    reply = asyncio.run(core.act(PREPARED.slug, "publish"))
    assert "не отправлена" in reply.text and not reply.buttons


def test_push_offer_and_json() -> None:
    assert core.push_offer(Path("/b/app"), 1, 1) is None
    offer = core.push_offer(Path("/b/app"), 0, 2)
    assert offer is not None
    assert core.to_json(offer) == {
        "text": "📦 В app неотправленных коммитов: 2.",
        "slug": "-",
        "buttons": [["📤 Отправить на GitHub", "push"]],
    }
    assert core.tracks_push("/b/app") and not core.tracks_push("/b/app--fix")


def test_core_has_no_ui_dependencies() -> None:
    code = Path(core.__file__).read_text(encoding="utf-8").split('"""', 2)[2]
    for forbidden in (
        "import aiogram",
        "from aiogram",
        "aiohttp",
        "telegram",
        "web_task",
    ):
        assert forbidden not in code
    pipeline = Path(tp.__file__).read_text(encoding="utf-8")
    assert "--force" not in pipeline and "--admin" not in pipeline


def test_adapters_are_thin() -> None:
    """Логика конвейера только в ядре: обёртки её не дублируют."""
    root = Path(core.__file__).parent
    for name in ("telegram/handlers/turnkey.py", "web.py", "telegram/codex_bridge.py"):
        code = (root / name).read_text(encoding="utf-8")
        for duplicated in (
            "tp.verify", "publish_review", "merge_pull_request", "MAX_FIX_ATTEMPTS",
            "wants_copy", "is_question", "restart_service",
        ):  # fmt: skip
            assert duplicated not in code, (name, duplicated)
