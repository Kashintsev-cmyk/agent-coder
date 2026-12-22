"""scaffold_project: структура, pyproject, source=<pkg>, идемпотентность."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agent_coder import scaffold
from agent_coder.scaffold import (
    ProjectProfile,
    bootstrap_project,
    package_name,
    scaffold_project,
)
from agent_coder.standard import collect_issues


@pytest.fixture(autouse=True)
def workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_CODER_BOTS_DIR", str(tmp_path))


def test_package_name_simple() -> None:
    assert package_name("demo") == "demo"


def test_package_name_hyphen_and_dot() -> None:
    assert package_name("my-bot.v2") == "my_bot_v2"


def test_package_name_starts_with_digit_rejected() -> None:
    with pytest.raises(ValueError):
        package_name("123abc")


def test_scaffold_creates_expected_files(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    r = scaffold_project("demo", target=base, git_init=False)
    assert "error" not in r
    assert r["package"] == "demo"
    for rel in (
        "pyproject.toml",
        "AGENTS.md",
        ".gitignore",
        "README.md",
        ".python-version",
        "docs/operations.md",
        ".github/workflows/ci.yml",
        "src/demo/__init__.py",
        "src/demo/__main__.py",
        "tests/test_smoke.py",
    ):
        assert (base / rel).is_file(), f"missing {rel}"


def test_offline(tmp_path):
    base = tmp_path / "demo"
    report = scaffold_project("demo", git_init=False)
    assert report["bootstrap"] == "pending"
    assert not (base / "uv.lock").exists()
    assert not (base / ".venv").exists()
    assert not list(base.glob("requirements*"))
    assert [issue.issue for issue in collect_issues(base)] == ["uv_lock_missing"]


def test_pyproject_valid_and_pkg_substituted(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, git_init=False)
    with open(base / "pyproject.toml", "rb") as f:
        data = tomllib.load(f)
    assert data["project"]["name"] == "demo"
    assert data["project"]["requires-python"] == ">=3.12"
    assert data["project"]["license"] == "LicenseRef-Proprietary"
    assert data["tool"]["coverage"]["run"]["source"] == ["demo"]
    assert data["tool"]["setuptools"]["packages"]["find"]["include"] == [
        "demo",
        "demo.*",
    ]
    assert data["tool"]["ruff"]["target-version"] == "py312"
    assert data["tool"]["mypy"]["files"] == ["src/demo"]
    assert data["tool"]["mypy"]["python_version"] == "3.12"


def test_readme_has_restart_section(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, git_init=False)
    text = (base / "README.md").read_text(encoding="utf-8")
    assert "systemctl" not in text
    assert "botctl" not in text


def test_readme_has_checks_section(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, git_init=False)
    text = (base / "README.md").read_text(encoding="utf-8")
    assert "ruff check ." in text
    assert "mypy" in text
    assert "pytest -q --cov --cov-report=term-missing" in text
    assert "bandit -q -r src" in text
    assert "pip-audit --skip-editable" in text
    assert "python -m build" in text


def test_requirements_dev_includes_extended_quality_tools(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, git_init=False)
    text = str(
        tomllib.loads((base / "pyproject.toml").read_text())["dependency-groups"]["dev"]
    )
    assert "mypy" in text
    assert "bandit" in text
    assert "pip-audit" in text
    assert "build" in text


def test_ci_runs_mypy(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, git_init=False)
    text = (base / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "mypy" in text
    assert "pytest -q --cov --cov-report=term-missing" in text
    assert "bandit -q -r src" in text
    assert "pip-audit --skip-editable" in text
    assert "python -m build" in text


def test_pyproject_no_app_placeholder(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, git_init=False)
    text = (base / "pyproject.toml").read_text(encoding="utf-8")
    assert 'source = ["app"]' not in text
    assert 'files = ["app"]' not in text


def test_hyphen_project_uses_underscore_package(tmp_path: Path) -> None:
    base = tmp_path / "my-bot"
    r = scaffold_project("my-bot", target=base, git_init=False)
    assert r["package"] == "my_bot"
    assert (base / "src/my_bot/__init__.py").is_file()
    with open(base / "pyproject.toml", "rb") as f:
        data = tomllib.load(f)
    assert data["tool"]["coverage"]["run"]["source"] == ["my_bot"]


def test_nonempty_target_errors(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    base.mkdir()
    (base / "existing.txt").write_text("x", encoding="utf-8")
    r = scaffold_project("demo", target=base, git_init=False)
    assert r.get("error") == "target_not_empty"


def test_existing_files_not_overwritten(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    base.mkdir()
    (base / "README.md").write_text("custom", encoding="utf-8")
    # target not empty -> error, README untouched
    r = scaffold_project("demo", target=base, git_init=False)
    assert r.get("error") == "target_not_empty"
    assert (base / "README.md").read_text(encoding="utf-8") == "custom"


def test_empty_existing_target_ok(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    base.mkdir()
    r = scaffold_project("demo", target=base, git_init=False)
    assert "error" not in r
    assert (base / "pyproject.toml").is_file()


def test_description_in_pyproject(tmp_path: Path) -> None:
    base = tmp_path / "demo"
    scaffold_project("demo", target=base, description="My bot", git_init=False)
    with open(base / "pyproject.toml", "rb") as f:
        data = tomllib.load(f)
    assert data["project"]["description"] == "My bot"


def test_git_init_creates_repo(tmp_path: Path) -> None:
    """Если git есть — repo создан, без автоматического коммита."""
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git not available")
    base = tmp_path / "demo"
    r = scaffold_project("demo", target=base, git_init=True)
    assert r.get("git") == "initialized", r.get("git")
    assert (base / ".git").is_dir()
    assert (
        subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=base).returncode
        != 0
    )
    for name in (
        ".env",
        ".env.local",
        "data/x",
        "a.db",
        "x.sqlite3",
        "a.log",
        "x.bak",
        ".venv/bin/python",
    ):
        assert subprocess.run(["git", "check-ignore", name], cwd=base).returncode == 0


@pytest.mark.parametrize("kind", ["app", "library", "web", "telegram", "cli"])
def test_profile(tmp_path, kind):
    base = tmp_path / "demo"
    report = scaffold_project(
        "demo",
        profile=ProjectProfile(
            kind=kind, stage="testing", purpose="commercial", python="3.13"
        ),
        git_init=False,
    )
    assert "error" not in report
    pp = tomllib.loads((base / "pyproject.toml").read_text())
    assert pp["tool"]["agent-coder"]["purpose"] == "commercial"
    assert pp["tool"]["agent-coder"]["stage"] == "testing"
    assert bool(pp["project"]["dependencies"]) == (kind in ("telegram", "web"))
    assert ("scripts" in pp["project"]) == (kind == "cli")
    assert (base / "src/demo/__main__.py").exists() == (kind != "library")
    assert not (base / "deploy").exists()
    assert (base / ".env.example").exists() == (kind == "telegram")
    assert [issue.issue for issue in collect_issues(base)] == ["uv_lock_missing"]
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0,'src'); from runpy import run_path; run_path('tests/test_smoke.py')['test_import']()",
        ],
        cwd=base,
        check=True,
    )


def test_toml_and_deployment(tmp_path):
    description = 'x"\n[project.scripts]\n@project@ = "\\😀'
    profile = ProjectProfile(
        kind="telegram", deploy="systemd", database="postgresql", python="3.11"
    )
    scaffold_project("demo", profile=profile, description=description)
    base = tmp_path / "demo"
    data = tomllib.loads((base / "pyproject.toml").read_text())
    assert data["project"]["description"] == description
    assert len(data["project"]["dependencies"]) == 2
    assert (base / ".env.example").read_text() == "BOT_TOKEN=\nDATABASE_URL=\n"
    assert not (base / ".env").exists()
    unit = (base / "deploy/demo.service").read_text()
    assert f"ExecStart={base}/.venv/bin/python -m demo" in unit
    assert f"EnvironmentFile={base}/.env" in unit
    assert [i.issue for i in collect_issues(base)] == ["uv_lock_missing"]


def test_docker_sqlite(tmp_path):
    scaffold_project("demo", profile=ProjectProfile(deploy="docker", database="sqlite"))
    base = tmp_path / "demo"
    assert "uv sync --locked" in (base / "deploy/Dockerfile").read_text()
    assert not (base / "data").exists()
    assert not (base / ".env.example").exists()
    assert not tomllib.loads((base / "pyproject.toml").read_text())["project"][
        "dependencies"
    ]


@pytest.mark.parametrize(
    "name", ["../x", "foo\n", "class", "ab-", "os", "x/y", "bad name"]
)
def test_bad_names(name):
    with pytest.raises(ValueError):
        scaffold_project(name)


def test_workspace(tmp_path, monkeypatch):
    (tmp_path / "demo").symlink_to(tmp_path / "absent")
    for path in [
        tmp_path / "demo",
        tmp_path.parent / "outside",
        tmp_path / "../escape",
    ]:
        with pytest.raises(ValueError):
            scaffold_project("demo", target=path)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    with pytest.raises(PermissionError):
        scaffold_project("other")


def test_bootstrap_timeout_retry(tmp_path, monkeypatch):
    calls = []

    def run(args, **kw):
        calls.append(args)
        if args[:2] == ["uv", "lock"]:
            (tmp_path / "demo/uv.lock").write_text("placeholder")
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(args, 1)

    monkeypatch.setattr(subprocess, "run", run)
    result = scaffold_project("demo", bootstrap=True, git_init=False)
    assert "timeout" in result["error"]
    assert result["bootstrap"] == "failed"
    bootstrap_project(tmp_path / "demo")
    assert calls[1] == calls[2] == ["uv", "sync", "--locked", "--group", "dev"]
    assert calls[3][:3] == ["uv", "pip", "check"]
    assert calls[4][-1] == "tests/test_smoke.py"


def test_invalid_lock_and_discovery(tmp_path):
    scaffold_project("demo", git_init=False)
    base = tmp_path / "demo"
    (base / "uv.lock").write_text("# placeholder")
    pp = base / "pyproject.toml"
    pp.write_text(pp.read_text().replace('where = ["src"]', 'where = ["."]'))
    assert {i.issue for i in collect_issues(base)} == {
        "uv_lock_invalid",
        "src_discovery_invalid",
    }


def test_github_confirmation_stages_only_scaffold(tmp_path, monkeypatch):
    from agent_coder.scaffold import prepare_initial_commit

    scaffold_project("demo", profile=ProjectProfile(kind="telegram"))
    base = tmp_path / "demo"
    (base / "private.txt").write_text("private")
    calls = []

    def record(cwd, args, timeout):
        calls.append(args)
        if args == ["uv", "lock"]:
            (base / "uv.lock").write_text("test lock")

    monkeypatch.setattr("agent_coder.scaffold._run", record)
    prepare_initial_commit(base, workspace=tmp_path)
    assert calls[0] == ["uv", "lock"]
    assert calls[1][:3] == ["git", "add", "--"]
    assert "private.txt" not in calls[1]
    assert "uv.lock" in calls[1]
    assert "commit" in calls[2]
    (base / "README.md").write_text("changed")
    with pytest.raises(ValueError):
        prepare_initial_commit(base, workspace=tmp_path)


def test_cli_json(tmp_path, monkeypatch, capsys):
    import json

    from agent_coder.scaffold_cli import main

    monkeypatch.setattr(
        sys,
        "argv",
        ["agent-coder-scaffold", "--project", "demo", "--kind", "web", "--json"],
    )
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["bootstrap"] == "pending"
    assert main() == 1
    assert json.loads(capsys.readouterr().out)["error"] == "target_not_empty"


def test_service_account_without_passwd_entry(monkeypatch):
    def missing(_id):
        raise KeyError(_id)

    monkeypatch.setattr(scaffold.pwd, "getpwuid", missing)
    monkeypatch.setattr(scaffold.grp, "getgrgid", missing)
    assert scaffold._service_account() == (str(os.geteuid()), str(os.getegid()))
