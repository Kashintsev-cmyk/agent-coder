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

from agent_coder.log_safety import mask_secrets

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
    """Окружение без секретов бота (M3): только whitelist-ключи.

    Использовать для subprocess, запускающих untrusted код (pytest в
    audited workspace). `*_KEY=`, `*_TOKEN=`, `*_SECRET=` из os.environ
    бота не утекают.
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


async def run_shell(
    cmd: str,
    *,
    cwd: str | Path | None = None,
    timeout: float = 300.0,
    max_bytes: int = 30_000,
    mask: bool = True,
    start_new_session: bool = True,
    env: dict[str, str] | None = None,
) -> ShellResult:
    """Запустить shell-команду. Никогда не бросает наружу.

    - timeout — секунды; при превышении — kill группы процессов.
    - max_bytes — обрезка каждого потока (0 = без обрезки).
    - mask — прогнать вывод через log_safety.mask_secrets.
    - start_new_session — новый session id у ребёнка, чтобы killpg убил
      и его потомков (важно для shell-пайпов).
    - env — окружение subprocess; None = наследовать os.environ (по умолчанию,
      backward-compat). Для untrusted-кода передавать clean_env() (M3).
    """
    try:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=start_new_session,
            env=env,
        )
    except Exception as e:
        logger.warning("run_shell: не удалось запустить процесс: %s", e)
        return ShellResult(returncode=-1, stdout="", stderr="", error=str(e))

    communicate = asyncio.create_task(proc.communicate())
    timed_out = False
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            asyncio.shield(communicate),
            timeout=timeout,
        )
    except TimeoutError:
        timed_out = True
        _kill_proc_tree(proc, use_group=start_new_session)
        # Дочитываем pipe после завершения процесса: сохраняем вывод,
        # который команда успела выдать до таймаута.
        with suppress(Exception):
            stdout_b, stderr_b = await communicate
        if "stdout_b" not in locals():
            stdout_b, stderr_b = b"", b""

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    if mask:
        stdout = mask_secrets(stdout)
        stderr = mask_secrets(stderr)

    stdout_bytes = stdout.encode("utf-8")
    stderr_bytes = stderr.encode("utf-8")
    stdout_truncated = max_bytes > 0 and len(stdout_bytes) > max_bytes
    stderr_truncated = max_bytes > 0 and len(stderr_bytes) > max_bytes
    if stdout_truncated:
        stdout = stdout_bytes[:max_bytes].decode("utf-8", errors="ignore")
        stdout += f"\n... (обрезано, захват {len(stdout_b)} байт)"
    if stderr_truncated:
        stderr = stderr_bytes[:max_bytes].decode("utf-8", errors="ignore")
        stderr += f"\n... (обрезано, захват {len(stderr_b)} байт)"

    return ShellResult(
        returncode=-1 if timed_out else (
            proc.returncode if proc.returncode is not None else 0
        ),
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        timed_out=timed_out,
        error=f"таймаут {timeout:.0f}с" if timed_out else "",
    )


def _kill_proc_tree(proc, *, use_group: bool) -> None:
    """Убить процесс; если он в новой сессии — убить всю группу."""
    if use_group and proc.pid:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    with suppress(Exception):
        proc.kill()
