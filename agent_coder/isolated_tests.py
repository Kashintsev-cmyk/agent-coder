"""Fixed offline Python checks in a separate Linux namespace, not shell escalation."""

import asyncio
import os
import stat
from contextlib import suppress
from pathlib import Path

from agent_coder.log_safety import mask_secrets
from agent_coder.workspace_lock import WorkspaceLease, git_layout, spawn

# Executed inside the same namespace as the test suite, not in the host bot.
PREFLIGHT = """
import asyncio
import socket
import sqlite3
import tempfile
from pathlib import Path

a, b = socket.socketpair()
with a, b:
    a.settimeout(2)
    b.settimeout(2)
    a.sendall(b"x")
    if b.recv(1) != b"x":
        raise RuntimeError("socketpair failed")
asyncio.run(asyncio.to_thread(lambda: None))
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
with tempfile.TemporaryDirectory() as tmp:
    with sqlite3.connect(Path(tmp) / "probe.sqlite") as db:
        db.execute("create table probe (id integer)")
import pytest
print("Preflight OK: socketpair, asyncio, loopback, SQLite, pytest")
"""
MAX_OUTPUT = 24_000
BWRAP = Path("/usr/bin/bwrap")


def check_allowed(workspace: Path, write: bool) -> bool:
    """Both executors: exact operator paths or owner-confirmed clone identity."""
    if not write:
        return False
    try:
        if not workspace.is_dir() or workspace.resolve(strict=True) != workspace:
            return False
    except (OSError, RuntimeError):
        return False
    allowed = os.getenv("TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES", "")
    if str(workspace) in {
        item.strip() for item in allowed.split(os.pathsep) if item.strip()
    }:
        return True
    if _development_project(workspace):
        return True
    from agent_coder.autonomy_grants import granted

    return granted(workspace)


DEV_AUTONOMY_ENV = "AGENT_CODER_DEV_AUTONOMY"


def _services_map() -> dict[str, list[str]] | None:
    """Карта «проект → службы» из botproject; None, если прочитать нельзя."""
    import ast
    import re

    try:
        text = (Path.home() / ".local" / "bin" / "botproject").read_text(
            encoding="utf-8"
        )
        match = re.search(r"^SERVICES=(\{.*\})\s*$", text, re.M)
        data = ast.literal_eval(match.group(1)) if match else None
    except (OSError, ValueError, SyntaxError):
        return None
    return data if isinstance(data, dict) else None


def _development_project(workspace: Path) -> bool:
    """Основная папка проекта без службы: проверки и локальные коммиты разрешены.

    Боевые проекты (есть служба) и копии идут только через разрешения; если
    карту служб прочитать нельзя, проект считается боевым.
    """
    if os.getenv(DEV_AUTONOMY_ENV, "1") == "0" or "--" in workspace.name:
        return False
    roots = {Path.home() / "bots", Path.home() / "projects"}
    git = workspace / ".git"
    if workspace.parent not in roots or git.is_symlink() or not git.is_dir():
        return False
    services = _services_map()
    return services is not None and not services.get(workspace.name)


def check_project_files(workspace: Path) -> None:
    """Refuse obvious sensitive data before mounting the selected clone."""
    from agent_coder.workspace_env import sensitive_data_path

    def fail(error: OSError) -> None:
        raise error

    count = 0
    for root, dirs, files in os.walk(workspace, followlinks=False, onerror=fail):
        if Path(root) == workspace:
            dirs[:] = [
                d for d in dirs if d not in {".git", ".venv", ".cache", ".codex-work"}
            ]
        for name in dirs + files:
            count += 1
            if count > 50_000:
                raise ValueError("Слишком много файлов для проверки изоляции")
            item = Path(root) / name
            if (
                item.is_symlink()
                or sensitive_data_path(str(item.relative_to(workspace)))
                or not (item.is_file() or item.is_dir())
                or (item.is_file() and item.stat().st_nlink > 1)
            ):
                raise ValueError(
                    "В рабочей копии есть ссылки или потенциальные секреты/БД"
                )


def command(workspace: Path, check: str) -> list[str]:
    """Only the project and system runtime are visible; project is read-only."""
    if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
        raise ValueError("Noncanonical workspace")
    if git_layout(workspace) != (workspace / ".git", workspace / ".git"):
        raise ValueError("Для изолированных тестов нужен отдельный clone")
    if workspace == Path("/home/botuser/bots/agent-coder"):
        raise ValueError("Используй отдельную копию для тестирования")
    if not BWRAP.is_file() or BWRAP.stat().st_mode & stat.S_ISUID:
        raise ValueError("Нужен обычный /usr/bin/bwrap без setuid")
    venv = workspace / ".venv"
    python = venv / "bin" / "python"
    if (
        not venv.is_dir()
        or venv.resolve() != venv
        or not python.is_file()
        or not (
            python.resolve().is_relative_to(venv)
            or python.resolve().is_relative_to("/usr")
        )
    ):
        raise ValueError("Нужно локальное .venv с системным Python; сначала /bootstrap")
    check_project_files(workspace)
    if check == "preflight":
        args = ["-I", "-B", "-c", PREFLIGHT]
    elif check == "pytest":
        args = [
            "-B",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp=/tmp/pytest",
        ]
    elif check == "ruff":
        args = ["-B", "-m", "ruff", "check", "--no-cache", "."]
    elif check in {"mypy-v2", "mypy-legacy"}:
        args = ["-B", "-m", "mypy", "--cache-dir=/tmp/mypy"]
        if check == "mypy-legacy":
            args.append(".")
    elif check == "bandit-v2":
        args = ["-B", "-m", "bandit", "-q", "-r", "src"]
    elif check == "bandit-legacy":
        args = ["-B", "-m", "bandit", "-r", ".", "-c", "bandit.yaml"]
    else:
        raise ValueError("Неизвестная проверка")
    scratch = "/tmp"  # nosec B108 - new private tmpfs inside bwrap only
    home = f"{scratch}/home"
    result = [
        str(BWRAP),
        "--unshare-user",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        scratch,
        "--dir",
        home,
        "--ro-bind",
        str(workspace),
        str(workspace),
        "--tmpfs",
        str(workspace / ".git"),
    ]
    for name in (".cache", ".codex-work"):
        item = workspace / name
        if os.path.lexists(item):
            if item.is_symlink() or not item.is_dir():
                raise ValueError("Небезопасный рабочий каталог")
            result.extend(["--tmpfs", str(item)])
    result.extend(
        [
            "--setenv",
            "HOME",
            home,
            "--setenv",
            "TMPDIR",
            scratch,
            "--setenv",
            "TMP",
            scratch,
            "--setenv",
            "TEMP",
            scratch,
            "--setenv",
            "LC_ALL",
            "C.UTF-8",
            "--setenv",
            "PATH",
            f"{venv}/bin:/usr/bin:/bin",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--chdir",
            str(workspace),
            "--",
            str(python),
            *args,
        ]
    )
    return result


async def _run(
    workspace: Path, lease: WorkspaceLease, check: str, timeout: int
) -> tuple[bool, str]:
    argv = await asyncio.to_thread(command, workspace, check)
    launch = asyncio.create_task(
        spawn(
            *argv,
            lease=lease,
            managed=True,
            cwd=lease.checked_cwd(workspace),
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    )
    proc = None
    try:
        try:
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:
            while not launch.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(launch)
            proc = launch.result()
            raise
        if proc.stdout is None:
            raise RuntimeError("Test output unavailable")
        out = bytearray()
        total = 0
        async with asyncio.timeout(timeout):
            while chunk := await proc.stdout.read(16384):
                total += len(chunk)
                out.extend(chunk[: max(0, MAX_OUTPUT - len(out))])
            code = await proc.wait()
        # Redact complete patterns and also a token cut at the output boundary.
        suffix = "X" * 64 if total > len(out) else ""
        output = mask_secrets(out.decode(errors="replace") + suffix)
        if suffix and output.endswith(suffix):
            output = output[: -len(suffix)]
        if suffix:
            output += "\n[вывод обрезан]"
        return code == 0, f"{check}: exit {code}\n{output}"
    except TimeoutError:
        return False, f"{check}: таймаут {timeout}с"
    finally:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            # Managed supervisor keeps the lease until all descendants exit.
            running_proc = proc

            async def finish() -> None:
                if running_proc.stdout is not None:
                    while await running_proc.stdout.read(16384):
                        pass
                await running_proc.wait()

            cleanup = asyncio.create_task(finish())
            deadline = asyncio.get_running_loop().time() + 10
            while not cleanup.done() and asyncio.get_running_loop().time() < deadline:
                with suppress(asyncio.CancelledError, TimeoutError):
                    await asyncio.wait_for(asyncio.shield(cleanup), 0.5)
            if not cleanup.done():
                cleanup.cancel()
                await asyncio.gather(cleanup, return_exceptions=True)
                raise RuntimeError(
                    "Изолированный процесс ещё завершается; lease сохранён"
                )
            cleanup.result()


async def run_suite(
    workspace: Path, lease: WorkspaceLease, check: str
) -> tuple[bool, str]:
    timeouts = {
        "preflight": 15,
        "pytest": 600,
        "ruff": 60,
        "mypy-v2": 180,
        "mypy-legacy": 180,
        "bandit-v2": 180,
        "bandit-legacy": 180,
    }
    if check not in timeouts:
        raise ValueError("Неизвестная проверка")
    if check != "preflight":
        ok, output = await _run(workspace, lease, "preflight", 15)
        if not ok:
            return False, "Sandbox preflight не прошёл. Тесты не запущены.\n" + output
    return await _run(workspace, lease, check, timeouts[check])
