"""«Задача под ключ»: имена, исключения и отказ до любых Git-операций."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_coder import task_pipeline as tp

NOW = datetime(2026, 12, 18, 23, 45, 7, tzinfo=UTC)


def test_slug_transliterates_and_is_safe() -> None:
    slug = tp.task_slug("Добавь сортировку сессий по дате!", NOW)
    assert slug == "dobav-sortirovku-ses-1218234507"
    assert tp._NAME.fullmatch(slug)


def test_slug_fallback_for_symbols_only() -> None:
    assert tp.task_slug("???", NOW) == "task-1218234507"


def test_clone_name_fits_isolate_rules() -> None:
    name = tp.clone_name("very-long-project-name-here", tp.task_slug("x" * 80, NOW))
    assert len(name) <= 40
    assert tp._NAME.fullmatch(name)
    assert name.startswith("very-long-pr--")
    assert name.endswith("-1218234507")  # метка времени не обрезается


def test_futures_excluded_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(tp.EXCLUDED_ENV, raising=False)
    assert tp.is_excluded(Path("/home/botuser/bots/futures_3.0"))
    assert not tp.is_excluded(Path("/home/botuser/bots/agent-coder"))


def test_exclusion_list_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tp.EXCLUDED_ENV, "futures_3.0, chat_bot")
    assert tp.is_excluded(Path("/x/chat_bot"))
    assert tp.is_excluded(Path("/x/futures_3.0"))


def test_prepare_refuses_excluded_before_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "futures_3.0"
    project.mkdir()
    monkeypatch.delenv(tp.EXCLUDED_ENV, raising=False)

    async def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("Git operation must not start")

    monkeypatch.setattr("agent_coder.workspace_lock.acquire", boom)
    with pytest.raises(ValueError, match="исключён"):
        asyncio.run(tp.prepare(project, "любая задача", now=NOW))


def test_pipeline_never_pushes_or_merges() -> None:
    source = Path(tp.__file__).read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    for forbidden in ("push_operation", '"push"', "merge --", "gh pr merge"):
        assert forbidden not in code
