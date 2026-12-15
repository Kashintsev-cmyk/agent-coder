"""Bounded read-only git views. Call while holding the workspace lease."""

import asyncio
import os
import signal
from contextlib import suppress
from pathlib import Path

from agent_coder.workspace_lock import WorkspaceLease, spawn

LIMIT = 256 * 1024


async def inspect_git(path: Path, lease: WorkspaceLease, *, diff: bool = False) -> str:
    if path != lease.root or not (path / ".git").exists():
        return "Недоступно · нужен корень Git"
    args = (
        [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=all",
            "HEAD",
        ]
        if diff
        else [
            "status",
            "--short",
            "--untracked-files=normal",
            "--ignore-submodules=all",
        ]
    )
    # Do not export known credential files. Never read untracked file contents.
    exclusions = [
        ".env*",
        "auth.json",
        "*.pem",
        "*.key",
        "*.p12",
        "id_rsa*",
        "*credential*",
        "*secret*",
        "*token*",
        ".codex/**",
    ]
    paths = [":(exclude,icase,glob)**/" + name for name in exclusions] if diff else []
    proc = await spawn(
        "/usr/bin/git",
        "--no-optional-locks",
        "--no-pager",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.quotePath=false",
        *args,
        "--",
        ".",
        *paths,
        lease=lease,
        cwd=path,
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        },
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdout
    output = bytearray()
    try:
        async with asyncio.timeout(6):
            while chunk := await proc.stdout.read(16384):
                output.extend(chunk)
                if len(output) > LIMIT:
                    return (
                        output[:LIMIT].decode(errors="replace")
                        + "\n[обрезано · 256 КиБ]"
                    )
            if await proc.wait():
                return "Git недоступен или нет HEAD"
            return output.decode(errors="replace") or "Нет отображаемых изменений"
    except TimeoutError:
        return "Git · таймаут"
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.communicate()
