"""Тесты инструмента check_project_standard."""

from __future__ import annotations

import json
from pathlib import Path

from agent_coder.tools import build_registry
from agent_coder.tools.check_project_standard import check_project_standard_tool
from agent_coder.tools.registry import ToolContext, ToolExecutionResult, ToolStatus

COMPLETE_PYPROJECT = """\
[project]
name = "demo"
version = "0.1.0"
license = "MIT"
requires-python = ">=3.12"

[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.ruff]
line-length = 88
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "W", "I", "UP", "B", "C4", "SIM"]

[tool.coverage.run]
source = ["demo"]

[tool.mypy]
python_version = "3.12"
files = ["demo"]

[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[tool.setuptools.packages.find]
include = ["demo*"]
"""


def _write_complete_skeleton(root: Path) -> None:
    (root / "pyproject.toml").write_text(COMPLETE_PYPROJECT, encoding="utf-8")
    for name in (
        "requirements.in",
        "requirements-dev.in",
        "requirements-dev.txt",
        ".gitignore",
        "README.md",
        "AGENTS.md",
    ):
        (root / name).write_text("", encoding="utf-8")
    (root / "tests").mkdir()


def _ctx(workspace: Path) -> ToolContext:
    return ToolContext(workspace=str(workspace))


async def _run(workspace: Path, path: str = ".") -> dict:
    result = await check_project_standard_tool.executor({"path": path}, _ctx(workspace))
    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    return json.loads(result.output)


# --- наличие файлов ---


def test_empty_project_reports_all_missing(tmp_path: Path) -> None:
    import asyncio

    data = asyncio.run(_run(tmp_path))
    assert data["score"] == "failures"
    missing = {i["path"] for i in data["issues"] if i["issue"] == "missing_file"}
    assert missing == {
        "pyproject.toml",
        "requirements.in",
        "requirements-dev.in",
        "requirements-dev.txt",
        ".gitignore",
        "README.md",
        "AGENTS.md",
    }
    assert any(i["issue"] == "missing_tests_dir" for i in data["issues"])


def test_complete_project_ok(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    data = asyncio.run(_run(tmp_path))
    assert data["score"] == "ok", data
    assert data["majors"] == 0
    assert data["minors"] == 0


# --- pyproject.toml секции ---


def test_app_in_coverage_source_flagged(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    p = tmp_path / "pyproject.toml"
    p.write_text(
        COMPLETE_PYPROJECT.replace('source = ["demo"]', 'source = ["app"]'),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [
        i for i in data["issues"] if i["issue"] == "coverage_source_placeholder_app"
    ]
    assert len(issues) == 1
    assert issues[0]["severity"] == "major"


def test_ruff_line_length_100_flagged(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    p = tmp_path / "pyproject.toml"
    p.write_text(
        COMPLETE_PYPROJECT.replace("line-length = 88", "line-length = 100"),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "ruff_line_length_not_88"]
    assert len(issues) == 1


def test_mypy_section_missing_flagged(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    p = tmp_path / "pyproject.toml"
    p.write_text(
        COMPLETE_PYPROJECT.replace(
            '[tool.mypy]\npython_version = "3.12"\nfiles = ["demo"]\n', ""
        ),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "mypy_section_missing"]
    assert issues, data["issues"]
    assert issues[0]["severity"] == "minor"


def test_mypy_files_placeholder_app_flagged(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    p = tmp_path / "pyproject.toml"
    p.write_text(
        COMPLETE_PYPROJECT.replace('files = ["demo"]', 'files = ["app"]'),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "mypy_files_placeholder_app"]
    assert issues, data["issues"]


def test_complete_skeleton_has_no_mypy_issue(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    data = asyncio.run(_run(tmp_path))
    assert not [i for i in data["issues"] if i["issue"].startswith("mypy")]


def test_pytest_testpaths_missing_flagged(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    p = tmp_path / "pyproject.toml"
    p.write_text(
        COMPLETE_PYPROJECT.replace('testpaths = ["tests"]\n', ""),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "pytest_testpaths_missing"]
    assert len(issues) == 1


def test_ruff_select_incomplete_flagged(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    p = tmp_path / "pyproject.toml"
    p.write_text(
        COMPLETE_PYPROJECT.replace(
            'select = ["E", "F", "W", "I", "UP", "B", "C4", "SIM"]',
            'select = ["E", "W", "UP"]',
        ),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "ruff_select_incomplete"]
    assert len(issues) == 1


def test_pyproject_unparseable_flagged(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "pyproject.toml").write_text("not = [valid toml", encoding="utf-8")
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "pyproject_unparseable"]
    assert len(issues) == 1
    assert issues[0]["severity"] == "major"


# --- CI / remote ---


def test_ci_missing_when_git_remote_present(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = git@example.com:x/y.git\n', encoding="utf-8"
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "ci_missing_with_remote"]
    assert len(issues) == 1


def test_ci_not_flagged_when_no_remote(tmp_path: Path) -> None:
    import asyncio

    _write_complete_skeleton(tmp_path)
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "ci_missing_with_remote"]
    assert issues == []


def test_ci_missing_base_quality_checks_flagged(tmp_path: Path) -> None:
    import asyncio

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "jobs:" + chr(10) + "  test:" + chr(10) + "    steps: []" + chr(10),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = {i["issue"] for i in data["issues"]}
    assert {
        "ci_ruff_check_missing",
        "ci_ruff_format_missing",
        "ci_mypy_missing",
        "ci_coverage_missing",
    }.issubset(issues)
    assert (
        not {
            "ci_bandit_missing",
            "ci_pip_audit_missing",
            "ci_build_missing",
        }
        & issues
    )


def test_ci_base_profile_satisfies_requirements(tmp_path: Path) -> None:
    import asyncio

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        chr(10).join(
            [
                "ruff check .",
                "ruff format --check .",
                "mypy",
                "pytest -q --cov --cov-report=term-missing",
            ]
        ),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = {i["issue"] for i in data["issues"]}
    assert (
        not {
            "ci_ruff_check_missing",
            "ci_ruff_format_missing",
            "ci_mypy_missing",
            "ci_coverage_missing",
        }
        & issues
    )


def test_ci_extended_profile_checked_when_declared(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "requirements-dev.in").write_text(
        chr(10).join(["bandit>=1.7", "pip-audit>=2.7", "build>=1.2"]),
        encoding="utf-8",
    )
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "jobs:" + chr(10) + "  test:" + chr(10) + "    steps: []" + chr(10),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = {i["issue"] for i in data["issues"]}
    assert {
        "ci_bandit_missing",
        "ci_pip_audit_missing",
        "ci_build_missing",
    }.issubset(issues)


def test_ci_extended_profile_detected_from_pyproject_dev_group(
    tmp_path: Path,
) -> None:
    import asyncio

    pyproject = COMPLETE_PYPROJECT.replace(
        'requires-python = ">=3.12"\n',
        'requires-python = ">=3.12"\n\n'
        "[project.optional-dependencies]\n"
        'dev = ["bandit>=1.7", "pip-audit>=2.7", "build>=1.2"]\n',
    )
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    for name in (
        "requirements.in",
        "requirements-dev.in",
        "requirements-dev.txt",
        ".gitignore",
        "README.md",
        "AGENTS.md",
    ):
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir()

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text("jobs:\n  test:\n    steps: []\n", encoding="utf-8")

    data = asyncio.run(_run(tmp_path))
    issues = {issue["issue"] for issue in data["issues"]}
    assert {
        "ci_bandit_missing",
        "ci_pip_audit_missing",
        "ci_build_missing",
    }.issubset(issues)


# --- path guards ---


async def _run_raw(workspace: Path, path: str) -> ToolExecutionResult:
    return await check_project_standard_tool.executor({"path": path}, _ctx(workspace))


def test_path_outside_workspace_errors(tmp_path: Path) -> None:
    import asyncio

    result = asyncio.run(_run_raw(tmp_path, "../etc"))
    assert result.status == ToolStatus.REJECTED
    assert result.output.startswith("Ошибка: путь вне workspace")


def test_non_directory_errors(tmp_path: Path) -> None:
    import asyncio

    f = tmp_path / "file.txt"
    f.write_text("x", encoding="utf-8")
    result = asyncio.run(_run_raw(tmp_path, "file.txt"))
    assert result.status == ToolStatus.ERROR
    assert result.output.startswith("Не директория")


# --- регистрация и read_only ---


def test_tool_registered_and_read_only() -> None:
    assert check_project_standard_tool.read_only is True
    assert check_project_standard_tool.requires_approval is False
    reg = build_registry()
    assert reg.get("check_project_standard") is check_project_standard_tool
    assert "check_project_standard" in {t.name for t in reg.all()}


# --- расширение: новые проверки (3.12 / license / target-version / packages / CI) ---


def test_requires_python_below_312_flagged(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "requires_python_below_312"]
    assert len(issues) == 1
    assert issues[0]["severity"] == "major"


def test_license_dict_flagged(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nlicense = { text = "MIT" }\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "license_legacy_dict"]
    assert len(issues) == 1
    assert issues[0]["severity"] == "major"


def test_ruff_target_version_not_py312_flagged(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff]\ntarget-version = "py310"\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [
        i for i in data["issues"] if i["issue"] == "ruff_target_version_not_py312"
    ]
    assert len(issues) == 1


def test_setuptools_packages_find_missing_flagged(tmp_path: Path) -> None:
    import asyncio

    (tmp_path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [
        i for i in data["issues"] if i["issue"] == "setuptools_packages_find_missing"
    ]
    assert len(issues) == 1
    assert issues[0]["severity"] == "major"


def test_ci_matrix_has_eol_python_flagged(tmp_path: Path) -> None:
    import asyncio

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "jobs:\n  test:\n    strategy:\n      matrix:\n"
        '        python-version: ["3.10", "3.11"]\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "ci_matrix_has_eol_python"]
    assert len(issues) == 1
    assert issues[0]["severity"] == "major"


def test_ci_matrix_missing_312_flagged(tmp_path: Path) -> None:
    import asyncio

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "jobs:\n  test:\n    strategy:\n      matrix:\n"
        '        python-version: ["3.10", "3.11"]\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [i for i in data["issues"] if i["issue"] == "ci_matrix_missing_312"]
    assert len(issues) == 1


# --- 2026-10-18: false-positive fixes (builder_bot) ---


def test_coverage_source_app_not_flagged_when_package_exists(
    tmp_path: Path,
) -> None:
    """source = ["app"] — placeholder, только если пакета app/ нет."""
    import asyncio

    _write_complete_skeleton(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        COMPLETE_PYPROJECT.replace('source = ["demo"]', 'source = ["app"]'),
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [
        i for i in data["issues"] if i["issue"] == "coverage_source_placeholder_app"
    ]
    assert issues == [], "app/ exists — not a placeholder"


def test_setuptools_packages_list_not_flagged(tmp_path: Path) -> None:
    """packages = ["app"] — валидная альтернатива packages.find."""
    import asyncio

    _write_complete_skeleton(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n'
        "[tool.setuptools]\n"
        'packages = ["app"]\n',
        encoding="utf-8",
    )
    data = asyncio.run(_run(tmp_path))
    issues = [
        i for i in data["issues"] if i["issue"] == "setuptools_packages_find_missing"
    ]
    assert issues == [], "packages list is valid"


def test_requirements_in_not_required_with_project_dependencies(
    tmp_path: Path,
) -> None:
    """[project] dependencies — альтернатива requirements.in."""
    import asyncio

    (tmp_path / "pyproject.toml").write_text(
        "[project]\n"
        'name = "x"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.12"\n'
        'license = "MIT"\n'
        'dependencies = ["requests>=2.0"]\n'
        "\n"
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n'
        "\n"
        "[tool.setuptools.packages.find]\n"
        'include = ["x*"]\n',
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    data = asyncio.run(_run(tmp_path))
    req_issues = [
        i
        for i in data["issues"]
        if i["issue"] == "missing_file" and i["path"] == "requirements.in"
    ]
    assert req_issues == [], "project.dependencies is a valid alternative"


async def test_pep440_and_src_app(tmp_path):
    _write_complete_skeleton(tmp_path)
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/__init__.py").write_text('"""Example."""\n')
    text = (
        COMPLETE_PYPROJECT.replace(">=3.12", ">=3.13, <4")
        .replace("py312", "py313")
        .replace('"3.12"', '"3.13"')
        .replace('["demo"]', '["app"]')
    )
    (tmp_path / "pyproject.toml").write_text(
        text.split("[tool.setuptools.packages.find]")[0]
    )
    assert (await _run(tmp_path))["issues"] == []
    (tmp_path / "pyproject.toml").write_text(
        text.replace(">=3.13, <4", ">=3.10, !=3.12")
    )
    assert "requires_python_below_312" in {
        i["issue"] for i in (await _run(tmp_path))["issues"]
    }


async def test_uv_dev_group_and_locked_ci(tmp_path):
    from agent_coder.scaffold import scaffold_project

    scaffold_project("demo", workspace=tmp_path, git_init=False)
    base = tmp_path / "demo"
    (base / "uv.lock").write_text(
        'version = 1\n[[package]]\nname="demo"\nversion="0.1.0"\nsource={editable="."}\n'
    )
    assert (await _run(base))["issues"] == []
    workflow = base / ".github/workflows/ci.yml"
    workflow.write_text(
        workflow.read_text().replace("--locked", "").replace("bandit", "other")
    )
    issues = {i["issue"] for i in (await _run(base))["issues"]}
    assert issues == {"ci_uv_unlocked", "ci_bandit_missing"}
