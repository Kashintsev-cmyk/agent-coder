"""Единый запуск shell-команд с таймаутом, маскированием, kill-группой.

Заменяет 3 почти одинаковых блока subprocess в:
- tools/run_command.py
- telegram/handlers.py::cb_server_op
- telegram/handlers.py::cb_audit_op
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from agent_coder import workspace_lock
from agent_coder.log_safety import mask_secrets
from agent_coder.workspace_env import project_uv_env

logger = logging.getLogger(__name__)


# M3 (8f0cd848): whitelist env для untrusted subprocess. Не пропускаем
# секреты бота (*_KEY, *_TOKEN, *_SECRET) в чужой pytest.
_CLEAN_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "PYTHONPATH",
    "PYTHONUNBUFFERED",
    # TEMP/TMP — не дубли TMPDIR: часть утилит читает только их. При
    # PrivateTmp=yes они указывают в воркспейс, иначе временные файлы
    # untrusted-подпроцесса уходят в невидимый снаружи /tmp.
    "TEMP",
    "TMP",
    "TMPDIR",
    "USER",
    "SHELL",
    "TERM",
)


def clean_env() -> dict[str, str]:
    """Окружение subprocess по whitelist без секретов процесса.

    Фильтрация окружения не ограничивает доступ к файловой системе и не
    является sandbox. Используется для `run_command` и `run_checks`, чтобы
    не передавать ключи провайдеров и токены бота дочерним процессам.
    """
    return {k: os.environ[k] for k in _CLEAN_ENV_KEYS if k in os.environ}


@dataclass(frozen=True)
class ShellResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False

    @property
    def output(self) -> str:
        """stdout или stderr, или заглушка."""
        return self.stdout or self.stderr or "(пусто)"

    @property
    def ok(self) -> bool:
        return not self.timed_out and not self.error


SHELL_SANDBOX_ENV = "AGENT_CODER_SHELL_SANDBOX"
BWRAP = "/usr/bin/bwrap"


def _git_common_dir(workspace: Path) -> Path | None:
    """Для worktree (.git — файл) вернуть общий .git основного репозитория."""
    marker = workspace / ".git"
    if not marker.is_file() or marker.is_symlink():
        return None
    text = marker.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text.removeprefix("gitdir:").strip())
    if not gitdir.is_absolute():
        gitdir = (workspace / gitdir).resolve()
    common = gitdir.parent.parent  # <repo>/.git/worktrees/<name> -> <repo>/.git
    return common if common.name == ".git" and common.is_dir() else None


def sandbox_argv(
    workspace: Path, cwd: str | Path | None, cmd: str, shell: str
) -> list[str]:
    """argv команды агента: система read-only, рабочая папка read-write.

    Модель доступа одна для обоих исполнителей (как workspace-write у Codex):
    правка только в рабочей папке, соседние проекты и всё остальное — чтение.
    """
    if os.getenv(SHELL_SANDBOX_ENV, "1") == "0":
        return [shell, "-c", cmd]
    workspace = Path(workspace).resolve()
    directory = Path(cwd).resolve() if cwd else workspace
    # Без отдельного пространства процессов: фоновые процессы агента живут и
    # держат аренду папки, как раньше; файловая защита остаётся.
    argv = [
        BWRAP,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--tmpfs", "/tmp",  # nosec B108 - private empty tmpfs inside bwrap
        "--bind", str(workspace), str(workspace),
    ]  # fmt: skip
    common = _git_common_dir(workspace)
    if common is not None:
        argv += ["--bind", str(common), str(common)]
    argv += ["--chdir", str(directory), "--", shell, "-c", cmd]
    return argv


async def run_shell(
    cmd: str,
    *,
    cwd: str | Path | None = None,
    timeout: float = 300.0,
    max_bytes: int = 30_000,
    mask: bool = True,
    start_new_session: bool = True,
    env: dict[str, str] | None = None,
    pipefail: bool = False,
) -> ShellResult:
    """Запустить shell-команду. Никогда не бросает наружу.

    - timeout — секунды; при превышении — kill группы процессов.
    - max_bytes — обрезка каждого потока (0 = без обрезки).
    - mask — прогнать вывод через log_safety.mask_secrets.
    - start_new_session — новый session id у ребёнка, чтобы killpg убил
      и его потомков (важно для shell-пайпов).
    - env — окружение subprocess; None = наследовать os.environ (по умолчанию,
      backward-compat). Для untrusted-кода передавать clean_env() (M3).
    - pipefail — запуск через Bash с проверкой статуса всех этапов конвейера.
    """
    if pipefail:
        cmd = "set -o pipefail\n" + cmd
    try:
        lease = workspace_lock.current_lease()
        if lease is not None:
            if env is not None:
                env = {**project_uv_env(lease.workspace), **env}
            proc = await workspace_lock.spawn(
                *sandbox_argv(
                    lease.workspace, cwd, cmd, "/bin/bash" if pipefail else "/bin/sh"
                ),
                cwd=str(cwd) if cwd else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            start_new_session = True
        else:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                executable="/bin/bash" if pipefail else None,
                cwd=str(cwd) if cwd else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=start_new_session,
                env=env,
            )
    except Exception as e:
        logger.warning("run_shell: не удалось запустить процесс: %s", e)
        return ShellResult(returncode=-1, stdout="", stderr="", error=str(e))

    stdout_task = asyncio.create_task(_capture_stream(proc.stdout, max_bytes))
    stderr_task = asyncio.create_task(_capture_stream(proc.stderr, max_bytes))
    wait_task = asyncio.create_task(proc.wait())
    tasks = (stdout_task, stderr_task, wait_task)
    try:
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        timed_out = bool(pending)
        if pending:
            _kill_proc_tree(proc, use_group=start_new_session)
            # Потомок может удерживать pipe даже после завершения shell.
            _, pending = await asyncio.wait(tasks, timeout=1.0)
            for task in pending:
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        _kill_proc_tree(proc, use_group=start_new_session)
        _, pending = await asyncio.wait(tasks, timeout=1.0)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    stdout_result, stderr_result, _ = results
    if isinstance(stdout_result, BaseException):
        logger.warning("run_shell: ошибка чтения stdout: %s", stdout_result)
        stdout_b, stdout_total, stdout_complete = b"", 0, False
    else:
        stdout_b, stdout_total, stdout_complete = stdout_result
    if isinstance(stderr_result, BaseException):
        logger.warning("run_shell: ошибка чтения stderr: %s", stderr_result)
        stderr_b, stderr_total, stderr_complete = b"", 0, False
    else:
        stderr_b, stderr_total, stderr_complete = stderr_result

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    stdout_truncated = not stdout_complete or (
        max_bytes > 0 and stdout_total > max_bytes
    )
    stderr_truncated = not stderr_complete or (
        max_bytes > 0 and stderr_total > max_bytes
    )
    if mask:
        stdout = _mask_captured(stdout, truncated=stdout_truncated)
        stderr = _mask_captured(stderr, truncated=stderr_truncated)

    if stdout_truncated:
        if stdout_complete:
            stdout += f"\n... (обрезано, получено {stdout_total} байт)"
        else:
            stdout += (
                f"\n... (вывод неполный: захвачено не менее {stdout_total} байт; "
                "чтение прервано)"
            )
    if stderr_truncated:
        if stderr_complete:
            stderr += f"\n... (обрезано, получено {stderr_total} байт)"
        else:
            stderr += (
                f"\n... (вывод неполный: захвачено не менее {stderr_total} байт; "
                "чтение прервано)"
            )

    return ShellResult(
        returncode=-1
        if timed_out
        else (proc.returncode if proc.returncode is not None else 0),
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        timed_out=timed_out,
        error=f"таймаут {timeout:.0f}с" if timed_out else "",
    )


def _mask_captured(text: str, *, truncated: bool) -> str:
    """Маскировать также секрет, обрезанный прямо на границе захвата."""
    if not truncated:
        return mask_secrets(text)
    sentinel = "A" * 64
    masked = mask_secrets(text + sentinel)
    return masked[: -len(sentinel)] if masked.endswith(sentinel) else masked


async def _capture_stream(
    stream: asyncio.StreamReader | None, max_bytes: int
) -> tuple[bytes, int, bool]:
    """Дочитать pipe до EOF, сохраняя не более max_bytes (0 = без лимита)."""
    if stream is None:
        return b"", 0, True
    chunks: list[bytes] = []
    kept = total = 0
    try:
        while chunk := await stream.read(64 * 1024):
            total += len(chunk)
            if max_bytes <= 0:
                chunks.append(chunk)
                kept += len(chunk)
            elif kept < max_bytes:
                part = chunk[: max_bytes - kept]
                chunks.append(part)
                kept += len(part)
    except asyncio.CancelledError:
        # Сохраняем уже захваченную часть при ограниченном drain после timeout.
        return b"".join(chunks), total, False
    return b"".join(chunks), total, True


def _kill_proc_tree(proc, *, use_group: bool) -> None:
    """Убить процесс; если он в новой сессии — убить всю группу."""
    if use_group and proc.pid:
        try:
            # При уже завершившемся shell getpgid(pid) не сработает, хотя
            # потомки всё ещё могут держать pipe открытым. Новая сессия
            # создаёт process group с pgid, равным pid лидера.
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    with suppress(Exception):
        proc.kill()
