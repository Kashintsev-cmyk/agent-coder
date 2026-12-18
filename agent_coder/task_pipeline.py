"""«Задача под ключ»: изолированная копия → работа агента → review-ветка.

Отраслевая схема (Copilot coding agent, Codex cloud, Claude Code on the web):
каждая задача получает свою чистую копию и свою ветку, подготовка идёт с сетью,
сам агент и проверки работают офлайн, результат попадает в отдельную
review-ветку проекта. Push в master, слияние и перезапуск служб здесь
не выполняются: они остаются за владельцем.

Модуль только склеивает уже проверенные операции (isolate, bootstrap,
isolated checks, integrate) и их защиты; новых прав он не выдаёт, кроме
разрешения на автономию для только что созданной копии — ровно как /isolate.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess  # nosec B404
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EXCLUDED_ENV = "AGENT_CODER_PIPELINE_EXCLUDED"
EXCLUDED_DEFAULT = ""  # все проекты; закрыть можно переменной окружения
MAX_FIX_ATTEMPTS = 3

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_TRANSLIT = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Prepared:
    source: Path
    clone: Path
    branch: str
    slug: str
    task: str = ""

    @property
    def review(self) -> str:
        return f"agent-{self.slug}"


def excluded_projects() -> set[str]:
    raw = os.getenv(EXCLUDED_ENV, EXCLUDED_DEFAULT)
    return {item.strip() for item in re.split(r"[,:;]", raw) if item.strip()}


def is_excluded(project: Path) -> bool:
    names = excluded_projects()
    return project.name in names or str(project) in names


def task_slug(task: str, now: datetime | None = None) -> str:
    """Короткое латинское имя задачи + метка времени (уникальность)."""
    words = re.findall(r"[a-z0-9]+", task.lower().translate(_TRANSLIT))
    base = "-".join(words[:4])[:20].strip("-") or "task"
    stamp = (now or datetime.now(UTC)).strftime("%m%d%H%M%S")
    return f"{base}-{stamp}"


def clone_name(project: str, slug: str) -> str:
    """Имя соседней копии: префикс проекта + slug, не длиннее 40 символов."""
    prefix = re.sub(r"[^A-Za-z0-9_.-]", "-", project).strip("-.")[:12] or "p"
    room = 40 - len(prefix) - 2
    if len(slug) > room:
        base, _, stamp = slug.rpartition("-")
        base = base[: max(room - len(stamp) - 1, 1)].rstrip("-.") or "t"
        slug = f"{base}-{stamp}"
    name = f"{prefix}--{slug}"
    if not _NAME.fullmatch(name):
        raise ValueError("Не удалось построить имя копии")
    return name


def _check_writable(source: Path, clone: Path) -> None:
    from agent_coder.telegram.git_operations import write_allowed

    if is_excluded(source):
        raise ValueError(
            f"Проект {source.name} исключён из режима «под ключ». Работай вручную."
        )
    if not write_allowed(source) or not write_allowed(clone):
        raise ValueError("Проект или копия вне области разрешённой записи")


async def prepare(source: Path, task: str, *, now: datetime | None = None) -> Prepared:
    """Этап 1: независимая копия HEAD в ветке agent/<slug> + автономия для неё."""
    source = source.resolve(strict=True)
    slug = task_slug(task, now)
    name = clone_name(source.name, slug)
    branch = f"agent/{slug}"
    clone = source.parent / name
    _check_writable(source, clone)

    from agent_coder.autonomy_grants import grant_new_clone
    from agent_coder.codex.git_operations import operation
    from agent_coder.workspace_lock import acquire

    lease = await acquire(source)
    try:
        fingerprint, _ = await operation(source, lease, "isolate", [name, branch])
        await operation(source, lease, "isolate", [name, branch], expected=fingerprint)
    finally:
        lease.release()

    clone = clone.resolve(strict=True)
    grant_new_clone(clone)
    return Prepared(
        source=source, clone=clone, branch=branch, slug=slug, task=task[:500]
    )


async def setup(prepared: Prepared) -> str:
    """Фаза подготовки (с сетью): окружение проекта в .venv копии.

    Тип проекта определяется на каждой задаче: проекты v2 идут через штатный
    bootstrap со smoke-тестом, остальные (старые и проекты в разработке) —
    через общий путь, как «setup script» у облачных агентов. При ошибке
    разрешение копии снимается.
    """
    try:
        return await asyncio.to_thread(_setup_sync, prepared.clone)
    except Exception as exc:
        from agent_coder.autonomy_grants import revoke

        revoke(prepared.clone)
        raise ValueError(f"Не удалось подготовить окружение: {exc}") from exc


def _pyproject(clone: Path) -> dict[str, Any]:
    path = clone / "pyproject.toml"
    if not path.is_file() or path.is_symlink():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _is_v2(data: dict[str, Any]) -> bool:
    from agent_coder.scaffold import is_v2

    return bool(data) and bool(is_v2(data))


def _setup_sync(clone: Path) -> str:
    data = _pyproject(clone)
    if _is_v2(data):
        from agent_coder.scaffold import bootstrap_project

        bootstrap_project(clone, workspace=clone.parent)
        return "Окружение готово (стандарт v2, smoke-тест пройден)"
    return _generic_setup(clone, data)


def _generic_setup(clone: Path, data: dict[str, Any], timeout: int = 600) -> str:
    """.venv на системном Python + зависимости проекта + pytest и ruff."""
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv не найден")
    for name in (".venv", "requirements.txt", "requirements-dev.txt", "pyproject.toml"):
        if (clone / name).is_symlink():
            raise ValueError(f"{name} — ссылка; подготовка остановлена")
    cache = Path.home() / ".cache" / "agent-coder"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cache / "setup-home"),
        "UV_CACHE_DIR": str(cache / "uv"),
        "UV_PYTHON_DOWNLOADS": "never",
        "LANG": "C.UTF-8",
    }
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)

    def run(args: list[str]) -> None:
        try:
            subprocess.run(  # nosec B603 - fixed argv, trusted owner project
                args,
                cwd=clone,
                env=env,
                check=True,
                timeout=timeout,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except subprocess.CalledProcessError as exc:
            tail = (exc.stdout or b"").decode(errors="replace")[-800:]
            raise RuntimeError(
                f"{args[1]} {args[2]}: exit {exc.returncode}\n{tail}"
            ) from exc

    python = clone / ".venv" / "bin" / "python"
    if not python.exists():
        run([uv, "venv", "--python", "/usr/bin/python3", str(clone / ".venv")])
    sources: list[str] = []
    for name in ("requirements.txt", "requirements-dev.txt"):
        if (clone / name).is_file():
            sources += ["-r", name]
    project = data.get("project", {})
    packages = [str(item) for item in project.get("dependencies", []) or []]
    dev = data.get("dependency-groups", {}).get("dev", []) or []
    packages += [item for item in dev if isinstance(item, str)]
    run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(python),
            *sources,
            *packages,
            "pytest",
            "ruff",
        ]
    )
    return "Окружение готово (общая подготовка: .venv, зависимости, pytest, ruff)"


def has_tests(clone: Path) -> bool:
    skip = {".venv", ".git", "node_modules", ".cache"}
    for path in clone.rglob("*.py"):
        if skip.intersection(path.relative_to(clone).parts):
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            return True
    return False


def uses_ruff(clone: Path) -> bool:
    data = _pyproject(clone)
    return (
        _is_v2(data)
        or "ruff" in data.get("tool", {})
        or (clone / "ruff.toml").is_file()
        or (clone / ".ruff.toml").is_file()
    )


def planned_checks(clone: Path) -> list[str]:
    """Только то, что в проекте реально есть: тесты и настроенный ruff."""
    checks = []
    if has_tests(clone):
        checks.append("pytest")
    if uses_ruff(clone):
        checks.append("ruff")
    return checks


async def verify(prepared: Prepared) -> tuple[bool, str]:
    """Офлайн-проверки в bwrap. Сеть и .git недоступны."""
    from agent_coder.isolated_tests import check_allowed, run_suite
    from agent_coder.workspace_lock import acquire

    if not check_allowed(prepared.clone, True):
        raise ValueError("Для копии нет разрешения на автономные проверки")
    checks = planned_checks(prepared.clone)
    if not checks:
        return True, (
            "⚠️ В проекте нет тестов и настроенного ruff: "
            "автоматически результат не проверен."
        )
    reports: list[str] = []
    lease = await acquire(prepared.clone)
    try:
        for check in checks:
            ok, output = await run_suite(prepared.clone, lease, check)
            if not ok and output.startswith("Sandbox preflight"):
                raise RuntimeError(
                    "Песочница проверок не работает (инфраструктура, не код): "
                    + output[-600:]
                )
            reports.append(f"{check}: {'ok' if ok else 'FAIL'}\n{output[-1500:]}")
            if not ok:
                return False, "\n\n".join(reports)
    finally:
        lease.release()
    return True, "\n\n".join(reports)


async def publish_review(prepared: Prepared) -> str:
    """Этап 3 (локально): перенести коммиты копии в review/agent-<slug> проекта."""
    from agent_coder.codex.integration import integrate
    from agent_coder.workspace_lock import acquire

    args = [prepared.clone.name, prepared.review]
    lease = await acquire(prepared.source)
    try:
        token, _ = await integrate(prepared.source, lease, args)
        _, result = await integrate(prepared.source, lease, args, expected=token)
    finally:
        lease.release()
    return result


# --- Хранение задач: кнопки в отчётах работают и после перезапуска бота ------

TASKS_FILE = "turnkey-tasks.json"


def _tasks_path() -> Path:
    from agent_coder.config import config

    return Path(config.SESSIONS_DIR) / TASKS_FILE


def save_tasks(tasks: dict[str, Prepared]) -> None:
    import json

    path = _tasks_path()
    data = {
        slug: {
            "source": str(p.source),
            "clone": str(p.clone),
            "branch": p.branch,
            "slug": p.slug,
            "task": p.task,
        }
        for slug, p in tasks.items()
    }
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(tmp, path)


def load_tasks() -> dict[str, Prepared]:
    import json

    try:
        raw = json.loads(_tasks_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    tasks: dict[str, Prepared] = {}
    for slug, item in raw.items() if isinstance(raw, dict) else []:
        try:
            tasks[slug] = Prepared(
                source=Path(item["source"]),
                clone=Path(item["clone"]),
                branch=str(item["branch"]),
                slug=str(item["slug"]),
                task=str(item.get("task", "")),
            )
        except (KeyError, TypeError):
            continue
    return tasks


# --- Публикация: review-ветка на GitHub и pull request -----------------------


def review_branch(prepared: Prepared) -> str:
    return f"review/{prepared.review}"


def repo_slug(url: str) -> str:
    match = re.fullmatch(
        r"git@github\.com:([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", url
    )
    if match is None:
        raise ValueError("Не GitHub SSH origin")
    return match.group(1)


def base_branch(source: Path) -> str:
    head = (source / ".git" / "HEAD").read_text(encoding="ascii").strip()
    match = re.fullmatch(r"ref: refs/heads/([A-Za-z0-9][A-Za-z0-9._/-]{0,199})", head)
    if match is None:
        raise ValueError("Проект не на обычной ветке")
    return match.group(1)


async def push_review(prepared: Prepared) -> str:
    """Отправить на GitHub ТОЛЬКО review/agent-*; вернуть SSH URL origin."""
    from agent_coder.codex.git_operations import operation
    from agent_coder.workspace_lock import acquire

    args = [review_branch(prepared)]
    lease = await acquire(prepared.source)
    try:
        token, preview = await operation(prepared.source, lease, "push", args)
        await operation(prepared.source, lease, "push", args, expected=token)
    finally:
        lease.release()
    match = re.search(r"git@github\.com:\S+", preview)
    if match is None:
        raise RuntimeError("Не удалось определить репозиторий GitHub")
    return match.group(0)


def _gh(args: list[str], timeout: int = 60) -> str:
    gh = shutil.which("gh")
    if gh is None:
        raise RuntimeError("gh не установлен")
    cache = Path.home() / ".cache" / "agent-coder" / "gh"
    cache.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "XDG_CACHE_HOME": str(cache),
        "XDG_STATE_HOME": str(cache),
        "LANG": "C.UTF-8",
    }
    result = subprocess.run(  # nosec B603 - fixed argv, no shell
        [gh, *args],
        cwd=cache,
        env=env,
        check=False,
        timeout=timeout,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[-600:])
    return result.stdout.strip()


async def open_pull_request(prepared: Prepared, url: str) -> str:
    """Pull request review → базовая ветка. Слияние здесь не выполняется."""
    repo = repo_slug(url)
    base = base_branch(prepared.source)
    title = (prepared.task.splitlines() or ["Задача агента"])[0][
        :120
    ] or "Задача агента"
    body = (
        f"Задача:\n\n{prepared.task}\n\n"
        f"Сделано агентом в режиме «под ключ», ветка `{prepared.branch}`. "
        "Офлайн-проверки в песочнице прошли. Слияние — только владельцем."
    )
    return await asyncio.to_thread(
        _gh,
        [
            "pr", "create", "--repo", repo, "--base", base,
            "--head", review_branch(prepared), "--title", title, "--body", body,
        ],
    )  # fmt: skip


# --- Финал: слияние на GitHub, обновление проекта на сервере, перезапуск -----


def origin_repo(source: Path) -> str:
    """owner/repo из remote.origin.url проекта (только GitHub SSH)."""
    from agent_coder.codex.git_operations import github_origin

    config = (source / ".git" / "config").read_text(encoding="utf-8")
    section = re.search(r'\[remote "origin"\]([^\[]*)', config)
    url = (
        re.search(r"^\s*url\s*=\s*(\S+)\s*$", section.group(1), re.M)
        if section
        else None
    )
    if url is None:
        raise ValueError("У проекта нет GitHub origin")
    return repo_slug(github_origin(url.group(1)))


def ci_state(rollup: list[dict[str, Any]]) -> str:
    """success | pending | failure по statusCheckRollup pull request."""
    state = "success"
    for item in rollup:
        status = str(item.get("status") or item.get("state") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()
        if status in {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "EXPECTED"}:
            state = "pending"
        elif conclusion in {
            "FAILURE",
            "CANCELLED",
            "TIMED_OUT",
            "ACTION_REQUIRED",
        } or status in {
            "FAILURE",
            "ERROR",
        }:
            return "failure"
    return state


async def merge_pull_request(prepared: Prepared) -> str:
    """Слить pull request review-ветки на GitHub — только при зелёном CI."""
    import json

    repo = origin_repo(prepared.source)
    branch = review_branch(prepared)
    raw = await asyncio.to_thread(
        _gh,
        ["pr", "view", branch, "--repo", repo, "--json", "url,state,statusCheckRollup"],
    )
    info = json.loads(raw)
    if info.get("state") == "MERGED":
        return str(info.get("url", ""))
    if info.get("state") != "OPEN":
        raise ValueError("Pull request закрыт")
    ci = ci_state(info.get("statusCheckRollup") or [])
    if ci == "pending":
        raise ValueError("CI ещё идёт — нажми «Слить» чуть позже")
    if ci == "failure":
        raise ValueError("CI красный — слияние остановлено")
    await asyncio.to_thread(
        _gh, ["pr", "merge", branch, "--repo", repo, "--merge"], 120
    )
    return str(info.get("url", ""))


def update_project(source: Path) -> str:
    """git pull --ff-only в проекте: только своя базовая ветка, чистые файлы, без хуков."""
    base = base_branch(source)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "LANG": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> str:
        result = subprocess.run(  # nosec B603 - fixed argv, owner project
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=source,
            env=env,
            check=False,
            timeout=120,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()[-500:])
        return result.stdout.strip()

    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("В проекте есть незакоммиченные изменения — обнови вручную")
    git("pull", "--ff-only", "--no-rebase", "origin", base)
    return git("log", "--oneline", "-1")


def project_services(source: Path) -> list[str]:
    """Службы проекта по карте botproject (SERVICES={'проект': [служба, ...]})."""
    import ast

    script = Path.home() / ".local" / "bin" / "botproject"
    try:
        text = script.read_text(encoding="utf-8")
    except OSError:
        return []
    match = re.search(r"^SERVICES=(\{.*\})\s*$", text, re.M)
    if match is None:
        return []
    try:
        mapping = ast.literal_eval(match.group(1))
    except (ValueError, SyntaxError):
        return []
    names = mapping.get(source.name, []) if isinstance(mapping, dict) else []
    return [
        n
        for n in names
        if isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", n)
    ]


def restart_service(name: str) -> None:
    """Перезапуск через systemd/polkit (без sudo); правило polkit задаёт владелец."""
    result = subprocess.run(  # nosec B603 B607 - fixed argv
        ["systemctl", "restart", "--no-ask-password", f"{name}.service"],
        check=False,
        timeout=60,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            (result.stderr or "").strip()[-300:]
            or "Нет права на перезапуск: нужно правило polkit для botuser"
        )
