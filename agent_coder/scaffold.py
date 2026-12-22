"""Offline project creation and explicit uv bootstrap shared by all transports."""

from __future__ import annotations

import grp
import importlib.resources
import json
import keyword
import os
import pwd
import re
import subprocess
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_coder.project_profile import OPTIONS, ProjectProfile, is_v2
from agent_coder.shell_runner import clean_env
from agent_coder.standard.paths import bots_dir


def package_name(project: str) -> str:
    pkg = project.replace("-", "_").replace(".", "_").lower()
    if (
        not re.fullmatch(r"[a-zA-Z](?:[a-zA-Z0-9._-]{0,38}[a-zA-Z0-9])?", project)
        or keyword.iskeyword(pkg)
        or pkg in sys.stdlib_module_names
    ):
        raise ValueError(f"недопустимое имя пакета: {project!r}")
    return pkg


def _read_template(name: str) -> str:
    files = importlib.resources.files("agent_coder.templates")
    return files.joinpath(name).read_text(encoding="utf-8")


def _build_files(
    project: str, package: str, description: str, profile: ProjectProfile, base: Path
) -> dict[str, str]:
    settings = tomllib.loads(_read_template("profile.toml"))
    kind = settings.get(profile.kind, {})
    db = settings.get(profile.database, {})
    env = [part["env"] for part in (kind, db) if "env" in part]
    run = f"python -m {package}"
    if profile.kind == "library":
        run = f'python -c "import {package}"'
    elif profile.kind == "cli":
        run = f"{project} --help"
    values = {
        **asdict(profile),
        "project": project,
        "package": package,
        "description": json.dumps(description, ensure_ascii=False).replace(
            "\x7f", r"\u007f"
        ),
        "target": "py" + profile.python.replace(".", ""),
        "matrix": json.dumps(
            ["3.12", "3.13"] if profile.python == "3.12" else [profile.python]
        ),
        "dependencies": json.dumps(
            kind.get("dependencies", []) + db.get("dependencies", [])
        ),
        "run": kind.get("run", "") + f"\n\n    {run}",
        "storage": db.get("storage", ""),
        "deployment": settings.get(profile.deploy, {})
        .get("deployment", "")
        .replace("@project@", project),
        "docker_env": kind.get("docker_env", ""),
        "docker_data": db.get("docker_data", ""),
    }

    def render(name: str) -> str:
        return re.sub(r"@(\w+)@", lambda m: values[m[1]], _read_template(name))

    values["scripts"] = render("scripts.tpl") if profile.kind == "cli" else ""
    src = f"src/{package}"
    files = {
        "pyproject.toml": render("pyproject-snippet.toml"),
        ".python-version": profile.python + "\n",
        ".gitignore": _read_template(".gitignore-base"),
        ".github/workflows/ci.yml": render("ci-template.yml"),
        "README.md": render("README.md"),
        "AGENTS.md": _read_template("AGENTS.md"),
        "docs/operations.md": render("operations.md"),
        f"{src}/__init__.py": render("init.tpl"),
        "tests/test_smoke.py": render("smoke.tpl"),
    }
    if profile.kind != "library":
        files[f"{src}/__main__.py"] = render(f"{profile.kind}.tpl")
    if env:
        files[".env.example"] = "\n".join(env) + "\n"
    if profile.deploy == "systemd":
        user, group = _service_account()
        if not re.fullmatch(r"[/\w.-]+", str(base)) or not all(
            re.fullmatch(r"[\w.-]+", x) for x in (user, group)
        ):
            raise ValueError("Недопустимый путь или учётная запись systemd")
        values.update(
            user=user,
            group=group,
            path=str(base),
            environment=f"EnvironmentFile={base}/.env\n" if env else "",
        )
        files[f"deploy/{project}.service"] = render("service.tpl")
    elif profile.deploy == "docker":
        files["deploy/Dockerfile"] = render("docker.tpl")
        files[".dockerignore"] = render("dockerignore.tpl")
    return files


def _service_account() -> tuple[str, str]:
    """User and group for the unit; systemd also accepts numeric ids."""
    uid, gid = os.geteuid(), os.getegid()
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = str(uid)
    try:
        group = grp.getgrgid(gid).gr_name
    except KeyError:
        group = str(gid)
    return user, group


def _target(path: Path, workspace: Path | None) -> Path:
    if os.geteuid() == 0:
        raise PermissionError("Создание и bootstrap от root запрещены")
    root = (workspace or bots_dir()).absolute()
    base = path.absolute()
    if (
        ".." in base.parts
        or base.parent != root
        or base == root
        or base.name.startswith(".")
    ):
        raise ValueError(f"путь вне workspace {root}")
    if any(p.is_symlink() for p in (base, *base.parents)):
        raise ValueError("Символические ссылки запрещены")
    return base


def _run(base: Path, args: list[str], timeout: int) -> None:
    from agent_coder.workspace_env import project_uv_env

    env = clean_env()
    env.pop("PYTHONPATH", None)
    if args[0] == "uv":
        env.update(project_uv_env(base))
    for key in (
        "UV_CACHE_DIR",
        "UV_OFFLINE",
        "UV_NO_INDEX",
        "UV_FIND_LINKS",
        "UV_PYTHON_DOWNLOADS",
        "SSL_CERT_FILE",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    env["UV_PROJECT_ENVIRONMENT"] = str(base / ".venv")
    try:
        subprocess.run(
            args, cwd=base, env=env, check=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{' '.join(args)}: timeout {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{' '.join(args)}: exit {exc.returncode}") from exc


def _ensure_lock(base: Path, timeout: int) -> None:
    if not (base / "uv.lock").exists():
        _run(base, ["uv", "lock"], timeout)
    if not (base / "uv.lock").is_file():
        raise RuntimeError("uv не создал локальный uv.lock")


def bootstrap_project(
    path: Path, *, workspace: Path | None = None, timeout: int = 180
) -> None:
    """Run only for a trusted project. Keep successful steps for retry."""
    base = _target(path, workspace)
    if not (base / "pyproject.toml").is_file() or any(
        (base / name).is_symlink()
        for name in ("pyproject.toml", ".python-version", "uv.lock", ".venv", "uv.toml")
    ):
        raise ValueError("Небезопасный или неполный проект")
    data = tomllib.loads((base / "pyproject.toml").read_text())
    if not is_v2(data):
        raise ValueError("bootstrap поддерживает только проекты v2")
    _ensure_lock(base, timeout)
    _run(base, ["uv", "sync", "--locked", "--group", "dev"], timeout)
    python = str(base / ".venv/bin/python")
    _run(base, ["uv", "pip", "check", "--python", python], timeout)
    _run(base, [python, "-m", "pytest", "-q", "tests/test_smoke.py"], timeout)


def scaffold_project(
    project: str,
    target: Path | None = None,
    *,
    description: str = "",
    git_init: bool = True,
    profile: ProjectProfile | None = None,
    workspace: Path | None = None,
    bootstrap: bool = False,
) -> dict[str, Any]:
    """Create one direct child of the configured workspace. Never commit or deploy."""
    package = package_name(project)
    base = _target(target or (workspace or bots_dir()) / project, workspace)
    report: dict[str, Any] = {
        "project": project,
        "package": package,
        "path": str(base),
        "created": [],
        "skipped": [],
        "bootstrap": "pending",
    }
    if base.exists() and not base.is_dir():
        return {**report, "error": "target_is_file"}
    if base.exists() and any(base.iterdir()):
        return {**report, "error": "target_not_empty"}
    files = _build_files(
        project, package, description, profile or ProjectProfile(), base
    )
    try:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        for rel, content in files.items():
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.parent.resolve() != path.parent:
                raise ValueError("Символические ссылки запрещены")
            with path.open("x", encoding="utf-8") as f:
                f.write(content)
            report["created"].append(rel)
        if git_init:
            _run(base, ["git", "init", "-q"], 10)
            report["git"] = "initialized"
        if bootstrap:
            report["bootstrap"] = "failed"
            bootstrap_project(base, workspace=workspace)
            report["bootstrap"] = "ready"

    except (OSError, RuntimeError, ValueError) as exc:
        report["error"] = str(exc)
    if bootstrap and (base / "uv.lock").is_file():
        report["created"].append("uv.lock")
    return report


def prepare_initial_commit(path: Path, *, workspace: Path) -> None:
    """Only after explicit GitHub confirmation. Publish just the unchanged scaffold."""
    base = _target(path, workspace)
    package = package_name(base.name)
    if not (base / ".git").is_dir() or (base / ".git").is_symlink():
        raise ValueError("Нет локального репозитория")
    if any(
        (base / name).is_symlink() for name in ("pyproject.toml", ".python-version")
    ):
        raise ValueError("Символические ссылки запрещены")
    data = tomllib.loads((base / "pyproject.toml").read_text())
    settings = data["tool"]["agent-coder"]
    profile = ProjectProfile(
        **{key: settings[key] for key in OPTIONS if key != "python"},
        python=(base / ".python-version").read_text().strip(),
    )
    files = _build_files(base.name, package, "", profile, base)
    for name, content in files.items():
        file = base / name
        if file.resolve() != file or file.read_text() != content:
            raise ValueError("Файлы изменились. Проверь их перед ручной публикацией.")
    if any(
        (base / name).exists() or (base / name).is_symlink()
        for name in ("uv.toml", "uv.lock", ".git/index")
    ):
        raise ValueError("Проект уже изменён. Проверь Git и lock перед публикацией.")
    _ensure_lock(base, 180)
    _run(base, ["git", "add", "--", *files, "uv.lock"], 10)
    _run(
        base,
        [
            "git",
            "-c",
            "user.name=agent-coder",
            "-c",
            "user.email=agent-coder@localhost",
            "commit",
            "-qm",
            "Initial commit",
        ],
        30,
    )
