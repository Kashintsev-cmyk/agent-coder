"""Инструмент проверки Python-проекта на соответствие стандарту agent-coder.

Читает структуру проекта и pyproject.toml, возвращает JSON с issues.
Проверка только для чтения.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from agent_coder import workspace_lock
from agent_coder.project_profile import is_v2, read_pyproject
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

logger = logging.getLogger(__name__)

REQUIRED_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements.in",
    "requirements-dev.in",
    "requirements-dev.txt",
    ".gitignore",
    "README.md",
    "AGENTS.md",
)
# Базовый профиль проверок; расширенные проверки описаны в project_standard.md.
REQUIRED_RUFF_SELECT: frozenset[str] = frozenset(
    {"E", "F", "W", "I", "UP", "B", "C4", "SIM"}
)


def _issue(
    path: str, severity: str, issue: str, expected: str, found: str
) -> dict[str, Any]:
    return {
        "path": path,
        "severity": severity,
        "issue": issue,
        "expected": expected,
        "found": found,
    }


def _has_remote(base: Path) -> bool:
    cfg = base / ".git" / "config"
    if not cfg.is_file():
        return False
    try:
        return "[remote" in cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _find_ruff() -> str | None:
    """ruff из PATH или из bin текущего интерпретатора (venv).

    Бот под systemd запускается из .venv/bin, но PATH systemd не
    содержит venv — shutil.which("ruff") вернул бы None, и F16
    молча не работал бы в production.
    """
    found = shutil.which("ruff")
    if found is not None:
        return found
    candidate = Path(sys.executable).parent / "ruff"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _python_minimum(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    try:
        specs = SpecifierSet(value)
    except InvalidSpecifier:
        return None
    floors = [
        Version(item.version.removesuffix(".*"))
        for item in specs
        if item.operator in {">=", ">", "==", "~="}
    ]
    if not floors:
        return None
    floor = max(floors)
    return floor.major, floor.minor


def _check_lock(base: Path, issues: list[dict[str, Any]]) -> None:
    lock = base / "uv.lock"
    if not lock.is_file():
        issues.append(
            _issue(
                "uv.lock", "major", "uv_lock_missing", "uv lock", "bootstrap required"
            )
        )
        return
    try:
        data = tomllib.loads(lock.read_text(encoding="utf-8"))
        packages = data.get("package")
        if (
            data.get("version") == 1
            and isinstance(packages, list)
            and packages
            and all(
                isinstance(pkg, dict) and pkg.get("name") and pkg.get("source")
                for pkg in packages
            )
        ):
            return
    except (OSError, ValueError):
        pass
    issues.append(
        _issue(
            "uv.lock", "major", "uv_lock_invalid", "uv lock", "invalid lock structure"
        )
    )


def _collect_issues(base: Path) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    pp, pp_error = read_pyproject(base)
    data = pp or {}
    project = _table(data.get("project"))
    tool = _table(data.get("tool"))
    v2 = is_v2(data)
    groups = _table(data.get("dependency-groups"))
    dev = groups.get("dev", [])
    extra = _table(project.get("optional-dependencies")).get("dev", [])
    dev_group = [
        item
        for group in (dev, extra)
        if isinstance(group, list)
        for item in group
        if isinstance(item, str)
    ]
    has_dev_group = bool(dev_group)
    deps = project.get("dependencies")
    has_project_deps = isinstance(deps, list)
    uv_profile = (
        v2
        or (base / "uv.lock").is_file()
        or ("dev" in groups and not (base / "requirements-dev.txt").exists())
    )
    minimum = _python_minimum(project.get("requires-python"))
    expected = minimum or (3, 12)
    if uv_profile:
        _check_lock(base, issues)
        if not isinstance(dev, list) or not dev:
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "dev_group_missing",
                    "[dependency-groups].dev",
                    "missing",
                )
            )
    if v2:
        required_tools = {
            "ruff",
            "mypy",
            "pytest",
            "pytest-asyncio",
            "pytest-cov",
            "bandit",
            "pip-audit",
            "build",
        }
        declared = (
            {
                re.split(r"[^a-zA-Z0-9._-]", item.strip())[0].lower().replace("_", "-")
                for item in dev
                if isinstance(item, str)
            }
            if isinstance(dev, list)
            else set()
        )
        if dev and (missing := required_tools - declared):
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "dev_tools_missing",
                    "dependency-groups.dev",
                    ", ".join(sorted(missing)),
                )
            )
        pin = base / ".python-version"
        try:
            version = pin.read_text().strip()
        except (OSError, ValueError):
            version = ""
        if version != f"{expected[0]}.{expected[1]}":
            issues.append(
                _issue(
                    ".python-version",
                    "major",
                    "python_pin_mismatch",
                    "requires-python",
                    version,
                )
            )
        if not has_project_deps:
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "dependencies_missing",
                    "project.dependencies",
                    "missing",
                )
            )
    for name in REQUIRED_FILES:
        if uv_profile and name.startswith("requirements"):
            continue
        if name == "requirements.in" and has_project_deps:
            continue
        if name == "requirements-dev.in" and has_dev_group:
            continue
        if (
            name == "requirements-dev.txt"
            and has_dev_group
            and not (base / "requirements-dev.in").is_file()
        ):
            continue
        if not (base / name).is_file():
            issues.append(
                _issue(name, "major", "missing_file", "file present", "not found")
            )
    if not (base / "tests").is_dir():
        issues.append(
            _issue(
                "tests/",
                "major",
                "missing_tests_dir",
                "directory present",
                "not found",
            )
        )

    # 2. pyproject.toml: парсинг + секции
    if pp_error is not None:
        issues.append(
            _issue(
                "pyproject.toml",
                "major",
                "pyproject_unparseable",
                "valid TOML",
                pp_error,
            )
        )
    elif pp is not None:
        pytest_opts = tool.get("pytest", {})
        if not isinstance(pytest_opts, dict):
            pytest_opts = {}
        ini = pytest_opts.get("ini_options", {})
        if not isinstance(ini, dict):
            ini = {}
        testpaths = ini.get("testpaths")
        if not (isinstance(testpaths, list) and "tests" in testpaths):
            issues.append(
                _issue(
                    "pyproject.toml",
                    "minor",
                    "pytest_testpaths_missing",
                    'testpaths = ["tests"]',
                    f"testpaths = {testpaths!r}",
                )
            )

        ruff = tool.get("ruff", {})
        if not isinstance(ruff, dict):
            ruff = {}
        ll = ruff.get("line-length")
        if ll != 88:
            issues.append(
                _issue(
                    "pyproject.toml",
                    "minor",
                    "ruff_line_length_not_88",
                    "line-length = 88",
                    f"line-length = {ll!r}",
                )
            )

        ruff_lint = ruff.get("lint", {})
        if not isinstance(ruff_lint, dict):
            ruff_lint = {}
        select = ruff_lint.get("select")
        if not (
            isinstance(select, list) and REQUIRED_RUFF_SELECT.issubset(set(select))
        ):
            issues.append(
                _issue(
                    "pyproject.toml",
                    "minor",
                    "ruff_select_incomplete",
                    f"select ⊇ {sorted(REQUIRED_RUFF_SELECT)}",
                    f"select = {select!r}",
                )
            )

        cov = tool.get("coverage", {})
        if not isinstance(cov, dict):
            cov = {}
        cov_run = cov.get("run", {})
        if not isinstance(cov_run, dict):
            cov_run = {}
        source = cov_run.get("source")
        # "app" — placeholder из шаблона, но у проекта может быть
        # реальный пакет app/ (builder_bot). Тогда это не placeholder.
        if (
            isinstance(source, list)
            and "app" in source
            and not (base / "app").is_dir()
            and not (base / "src/app").is_dir()
        ):
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "coverage_source_placeholder_app",
                    'source = ["<package_name>"]',
                    f"source = {source!r}",
                )
            )

        mypy = tool.get("mypy", {})
        if not isinstance(mypy, dict):
            mypy = {}
        if not mypy:
            issues.append(
                _issue(
                    "pyproject.toml",
                    "minor",
                    "mypy_section_missing",
                    "[tool.mypy] с files = [<package>]",
                    "секции [tool.mypy] нет",
                )
            )
        else:
            files = mypy.get("files")
            if isinstance(files, str):
                files = [files]
            if (
                isinstance(files, list)
                and files
                and "app" in files
                and not (base / "app").is_dir()
                and not (base / "src/app").is_dir()
            ):
                issues.append(
                    _issue(
                        "pyproject.toml",
                        "minor",
                        "mypy_files_placeholder_app",
                        'files = ["<package_name>"]',
                        f"files = {files!r}",
                    )
                )

        # 4. requires-python: стандарт — 3.12+
        rp = project.get("requires-python")
        if minimum is None or minimum[0] != 3 or minimum < ((3, 11) if v2 else (3, 12)):
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "requires_python_below_312",
                    'requires-python = ">=3.12"',
                    f"requires-python = {rp!r}",
                )
            )

        # 5. license: PEP 639 — строка, не {text=...}
        lic = project.get("license")
        if isinstance(lic, dict):
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "license_legacy_dict",
                    'license = "<SPDX>"',
                    f"license = {lic!r} (legacy PEP 621; setuptools>=77 with license-files rejects it)",
                )
            )

        # 6. ruff target-version: py312
        tv = ruff.get("target-version") if isinstance(ruff, dict) else None
        target = f"py{expected[0]}{expected[1]}"
        if tv != target:
            issues.append(
                _issue(
                    "pyproject.toml",
                    "minor",
                    "ruff_target_version_not_py312",
                    f'target-version = "{target}"',
                    f"target-version = {tv!r}",
                )
            )

        # 7. setuptools: package discovery (иначе pip install -e . падает)
        bs = pp.get("build-system", {}) if isinstance(pp, dict) else {}
        if v2 and _table(bs).get("build-backend") != "setuptools.build_meta":
            issues.append(
                _issue(
                    "pyproject.toml",
                    "major",
                    "build_backend_missing",
                    "setuptools.build_meta",
                    "missing",
                )
            )
        if isinstance(bs, dict):
            requires = bs.get("requires", [])
            uses_setuptools = v2 or (
                isinstance(requires, list)
                and any("setuptools" in str(r) for r in requires)
            )
            if uses_setuptools:
                st = tool.get("setuptools", {}) if isinstance(tool, dict) else {}
                if not isinstance(st, dict):
                    st = {}
                raw_pkgs = st.get("packages")
                pkgs = raw_pkgs if isinstance(raw_pkgs, dict) else {}
                has_find = isinstance(pkgs.get("find"), dict)
                has_py_modules = bool(st.get("py-modules"))
                # packages = ["app"] — валидная альтернатива
                # packages.find (явный список пакетов).
                has_packages_list = isinstance(raw_pkgs, list) and bool(raw_pkgs)
                src_packages = [
                    p.parent.name for p in (base / "src").glob("*/__init__.py")
                ]
                if v2:
                    find = _table(pkgs.get("find"))
                    package = (
                        str(project.get("name", ""))
                        .lower()
                        .replace("-", "_")
                        .replace(".", "_")
                    )
                    patterns = find.get("include", ["*"])
                    exclude = find.get("exclude", [])
                    if (
                        source != [package]
                        or mypy.get("files") != [f"src/{package}"]
                        or mypy.get("python_version") != version
                    ):
                        issues.append(
                            _issue(
                                "pyproject.toml",
                                "minor",
                                "src_tools_mismatch",
                                f"coverage={package}, mypy=src/{package}, Python {version}",
                                "check tool settings",
                            )
                        )
                    if (
                        package not in src_packages
                        or find.get("where") != ["src"]
                        or not isinstance(patterns, list)
                        or not isinstance(exclude, list)
                        or any(
                            isinstance(pat, str) and fnmatchcase(package, pat)
                            for pat in exclude
                        )
                        or not any(
                            isinstance(pat, str) and fnmatchcase(package, pat)
                            for pat in patterns
                            if pat
                        )
                    ):
                        issues.append(
                            _issue(
                                "pyproject.toml",
                                "major",
                                "src_discovery_invalid",
                                f"src/{package}",
                                "check packages.find",
                            )
                        )
                elif not (
                    has_find or has_py_modules or has_packages_list or src_packages
                ):
                    issues.append(
                        _issue(
                            "pyproject.toml",
                            "major",
                            "setuptools_packages_find_missing",
                            "[tool.setuptools.packages.find] или py-modules",
                            "не найдено; `pip install -e .` упадёт на package discovery",
                        )
                    )

    # Для старых проектов CI обязателен только при наличии remote.
    if (v2 or _has_remote(base)) and not (
        base / ".github" / "workflows" / "ci.yml"
    ).is_file():
        issues.append(
            _issue(
                ".github/workflows/ci.yml",
                "minor",
                "ci_missing_with_remote",
                "ci.yml present",
                "not found",
            )
        )

    # CI matrix follows the selected Python floor.
    ci_path = base / ".github" / "workflows" / "ci.yml"
    if ci_path.is_file():
        try:
            ci_text = ci_path.read_text(encoding="utf-8")
        except OSError:
            ci_text = ""
        required_ci_checks = {
            "ci_ruff_check_missing": "ruff check ." in ci_text,
            "ci_ruff_format_missing": "ruff format --check ." in ci_text,
            "ci_mypy_missing": bool(
                re.search(
                    r"(?m)^\s*(?:run:\s*)?(?:python(?:3)?\s+-m\s+)?mypy(?:\s|$)",
                    ci_text,
                )
            ),
            "ci_coverage_missing": (
                "pytest" in ci_text
                and "--cov" in ci_text
                and "--cov-report=term-missing" in ci_text
            ),
        }

        # Расширенный профиль проверяем, когда проект объявляет инструменты
        # в requirements-dev.in или в [project.optional-dependencies].dev.
        dev_requirements = base / "requirements-dev.in"
        try:
            dev_text = dev_requirements.read_text(encoding="utf-8")
        except OSError:
            dev_text = ""

        dev_text += "\n" + "\n".join(dev_group)
        if uv_profile and not re.search(
            r"(?m)^\s*(?:(?:-\s*)?run:\s*)?uv sync [^#\n]*--locked\b", ci_text
        ):
            issues.append(
                _issue(
                    ".github/workflows/ci.yml",
                    "major",
                    "ci_uv_unlocked",
                    "uv sync --locked",
                    "missing",
                )
            )

        extended_checks = {
            "ci_bandit_missing": (
                re.search(r"(?m)^\s*bandit(?:[<=>\s]|$)", dev_text),
                "bandit",
            ),
            "ci_pip_audit_missing": (
                re.search(r"(?m)^\s*pip-audit(?:[<=>\s]|$)", dev_text),
                "pip-audit",
            ),
            "ci_build_missing": (
                re.search(r"(?m)^\s*build(?:[<=>\s]|$)", dev_text),
                "python -m build",
            ),
        }
        for issue, (is_declared, command) in extended_checks.items():
            if is_declared or v2:
                required_ci_checks[issue] = command in ci_text

        expected_checks = {
            "ci_ruff_check_missing": "ruff check .",
            "ci_ruff_format_missing": "ruff format --check .",
            "ci_mypy_missing": "mypy",
            "ci_coverage_missing": "pytest with coverage",
            "ci_bandit_missing": "Bandit security scan",
            "ci_pip_audit_missing": "pip-audit dependency scan",
            "ci_build_missing": "python -m build",
        }
        for issue, present in required_ci_checks.items():
            if not present:
                issues.append(
                    _issue(
                        ".github/workflows/ci.yml",
                        "minor",
                        issue,
                        f"CI runs {expected_checks[issue]}",
                        "command not found",
                    )
                )
        m = re.search(r"python-version:\s*\[([^\]]+)\]", ci_text)
        if m:
            versions = m.group(1)
            minors = [int(x) for x in re.findall(r"\b3\.(\d+)\b", versions)]
            threshold = expected[1] if v2 else 12
            has_new = any(x >= threshold for x in minors)
            has_eol = any(x < threshold for x in minors)
            if has_eol:
                issues.append(
                    _issue(
                        ".github/workflows/ci.yml",
                        "major",
                        "ci_matrix_has_eol_python",
                        'python-version: ["3.12", "3.13"]',
                        f"versions=[{versions.strip()}]",
                    )
                )
            if not has_new:
                issues.append(
                    _issue(
                        ".github/workflows/ci.yml",
                        "major",
                        "ci_matrix_missing_312",
                        'python-version: ["3.12", "3.13"]',
                        f"versions=[{versions.strip()}]",
                    )
                )

    # 10. ruff format applied? (F16)
    #     skip если ruff нет в PATH или нет pyproject — не false-positive.
    if (base / "pyproject.toml").is_file():
        ruff = _find_ruff()
        if ruff is not None:
            proc: subprocess.CompletedProcess[bytes] | None
            try:
                args = (ruff, "format", "--check", "--no-cache", ".")
                lease = workspace_lock.current_lease()
                ruff_command, fds = lease.command(*args) if lease else (args, ())
                proc = subprocess.run(
                    ruff_command,
                    pass_fds=fds,
                    start_new_session=lease is not None,
                    cwd=base,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                proc = None
            if proc is not None and proc.returncode != 0:
                out = (proc.stderr or proc.stdout or b"").decode(
                    "utf-8", errors="replace"
                )
                out = out.strip()
                lines = out.splitlines()
                first = lines[-1] if lines else "some files need formatting"
                issues.append(
                    _issue(
                        ".",
                        "minor",
                        "ruff_format_not_applied",
                        "ruff format --check passes",
                        first[:120],
                    )
                )

    return issues


def _summarize(issues: list[dict[str, Any]]) -> dict[str, Any]:
    majors = sum(1 for i in issues if i["severity"] == "major")
    minors = sum(1 for i in issues if i["severity"] == "minor")
    score = "failures" if majors else ("warnings" if minors else "ok")
    return {"score": score, "majors": majors, "minors": minors, "issues": issues}


async def _execute_result(
    args: dict[str, Any], ctx: ToolContext
) -> ToolExecutionResult:
    sub = (args.get("path") or ".").strip()
    base = Path(ctx.workspace).resolve()
    target = (base / sub).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return ToolExecutionResult(
            f"Ошибка: путь вне workspace: {sub}", ToolStatus.REJECTED
        )
    if not target.is_dir():
        return ToolExecutionResult(f"Не директория: {sub}", ToolStatus.ERROR)
    issues = await asyncio.to_thread(_collect_issues, target)
    output = json.dumps(_summarize(issues), ensure_ascii=False, indent=2)
    return ToolExecutionResult(output, ToolStatus.SUCCESS_NO_CHANGE)


async def _execute(args: dict[str, Any], ctx: ToolContext) -> str:
    """Compatibility wrapper for callers expecting plain output text."""
    return (await _execute_result(args, ctx)).output


check_project_standard_tool = Tool(
    name="check_project_standard",
    description=(
        "Проверить Python-проект на соответствие стандарту agent-coder: "
        "обязательные файлы, секции pyproject.toml, tests/, CI. "
        "Возвращает JSON: score, majors, minors, issues. Только чтение."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Подпапка workspace (по умолчанию '.')",
            },
        },
    },
    executor=_execute_result,
    requires_approval=False,
    read_only=True,
)
