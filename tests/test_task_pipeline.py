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


def test_no_projects_excluded_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(tp.EXCLUDED_ENV, raising=False)
    assert tp.excluded_projects() == set()
    assert not tp.is_excluded(Path("/home/botuser/bots/futures_3.0"))


def test_exclusion_list_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tp.EXCLUDED_ENV, "futures_3.0, chat_bot")
    assert tp.is_excluded(Path("/x/chat_bot"))
    assert tp.is_excluded(Path("/x/futures_3.0"))


def test_prepare_refuses_excluded_before_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "futures_3.0"
    project.mkdir()
    monkeypatch.setenv(tp.EXCLUDED_ENV, "futures_3.0")

    async def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("Git operation must not start")

    monkeypatch.setattr("agent_coder.workspace_lock.acquire", boom)
    with pytest.raises(ValueError, match="исключён"):
        asyncio.run(tp.prepare(project, "любая задача", now=NOW))


def test_pipeline_never_pushes_or_merges() -> None:
    source = Path(tp.__file__).read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    for forbidden in ("push_operation", "--force", "--admin", "--auto"):
        assert forbidden not in code
    # Push только review-ветки задачи, никогда текущей/основной.
    assert code.count('"push"') == 2
    assert "args = [review_branch(prepared)]" in code


def _project(
    tmp_path: Path, pyproject: str = "", files: dict[str, str] | None = None
) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    if pyproject:
        (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    for name, text in (files or {}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_checks_only_what_project_has(tmp_path: Path) -> None:
    bare = _project(tmp_path, files={"bot.py": "print(1)\n"})
    assert tp.planned_checks(bare) == []


def test_tests_without_ruff_config_skip_ruff(tmp_path: Path) -> None:
    root = _project(tmp_path, "[project]\nname='x'\n", {"tests/test_a.py": ""})
    assert tp.planned_checks(root) == ["pytest"]


def test_ruff_when_configured(tmp_path: Path) -> None:
    root = _project(
        tmp_path, "[tool.ruff]\nline-length = 88\n", {"tests/test_a.py": ""}
    )
    assert tp.planned_checks(root) == ["pytest", "ruff"]


def test_tests_inside_venv_are_ignored(tmp_path: Path) -> None:
    root = _project(tmp_path, files={".venv/lib/test_x.py": ""})
    assert tp.planned_checks(root) == []


def test_setup_failure_revokes_grant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    revoked: list[Path] = []
    monkeypatch.setattr("agent_coder.autonomy_grants.revoke", revoked.append)

    def boom(clone: Path) -> str:
        raise RuntimeError("uv failed")

    monkeypatch.setattr(tp, "_setup_sync", boom)
    prepared = tp.Prepared(
        source=tmp_path, clone=tmp_path / "c", branch="agent/x", slug="x"
    )
    with pytest.raises(ValueError, match="Не удалось подготовить окружение"):
        asyncio.run(tp.setup(prepared))
    assert revoked == [tmp_path / "c"]


def test_review_push_accepts_only_agent_review_branches() -> None:
    from agent_coder.codex.git_operations import REVIEW_PUSH

    assert REVIEW_PUSH.fullmatch("review/agent-fix-1218000000")
    for bad in (
        "master",
        "main",
        "review/other",
        "review/agent-",
        "agent/x",
        "review/agent-x;rm",
    ):
        assert not REVIEW_PUSH.fullmatch(bad)


def test_repo_slug_from_ssh_origin() -> None:
    assert (
        tp.repo_slug("git@github.com:Kashintsev-cmyk/agent-coder.git")
        == "Kashintsev-cmyk/agent-coder"
    )
    with pytest.raises(ValueError):
        tp.repo_slug("https://github.com/a/b.git")


def test_base_branch_reads_head(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/master\n")
    assert tp.base_branch(tmp_path) == "master"


def test_tasks_survive_restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tp, "_tasks_path", lambda: tmp_path / "tasks.json")
    item = tp.Prepared(
        source=tmp_path, clone=tmp_path / "c", branch="agent/x", slug="x", task="t"
    )
    tp.save_tasks({"x": item})
    assert tp.load_tasks() == {"x": item}
    assert (tmp_path / "tasks.json").stat().st_mode & 0o077 == 0


def test_ci_state() -> None:
    ok = [{"status": "COMPLETED", "conclusion": "SUCCESS"}]
    assert tp.ci_state(ok) == "success"
    assert tp.ci_state([]) == "success"
    assert tp.ci_state(ok + [{"status": "IN_PROGRESS"}]) == "pending"
    assert (
        tp.ci_state(ok + [{"status": "COMPLETED", "conclusion": "FAILURE"}])
        == "failure"
    )


def test_origin_repo(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        '[core]\n\tbare = false\n[remote "origin"]\n\turl = git@github.com:me/app.git\n'
    )
    assert tp.origin_repo(tmp_path) == "me/app"


def test_project_services(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = tmp_path / ".local" / "bin" / "botproject"
    script.parent.mkdir(parents=True)
    script.write_text("x=1\nSERVICES={'app':['app-bot','bad;rm'],'other':['o']}\n")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert tp.project_services(tmp_path / "app") == ["app-bot"]
    assert tp.project_services(tmp_path / "none") == []
