"""Bounded read-only git views. Call while holding the workspace lease."""

import asyncio
import os
import signal
import stat
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from agent_coder.workspace_lock import WorkspaceLease, git_layout, spawn

LIMIT = 256 * 1024


def _metadata(path: Path, clean: Path) -> bool:
    """Expose local Git data, never repository configuration."""

    def fail(error: OSError) -> None:
        raise error

    deadline = monotonic() + 6
    layout = git_layout(path)
    if layout is None:
        return False
    private, common = layout
    for name in ("objects/info/alternates", "objects/info/http-alternates"):
        if os.path.lexists(common / name):
            return False
    for name in ("HEAD", "objects", "refs", "index", "packed-refs"):
        source = (private if name in {"HEAD", "index"} else common) / name
        if name in {"index", "packed-refs"} and not os.path.lexists(source):
            continue
        if name in {"objects", "refs"}:
            if not stat.S_ISDIR(source.lstat().st_mode):
                return False
            for _, dirs, files, fd in os.fwalk(source, onerror=fail):
                for entry in dirs + files:
                    if monotonic() > deadline:
                        return False
                    mode = os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode
                    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        return False
        elif not stat.S_ISREG(source.lstat().st_mode):
            return False
        if name == "HEAD":
            with source.open("rb") as stream:
                (clean / name).write_bytes(stream.read(4096))
        else:
            (clean / name).symlink_to(source)
    return True


async def inspect_git(path: Path, lease: WorkspaceLease, *, diff: bool = False) -> str:
    if path != lease.root or not (path / ".git").exists():
        return "Недоступно · нужен корень Git"
    with TemporaryDirectory() as tmp:
        clean = Path(tmp)
        try:
            lease.checked_cwd(path)
            if await asyncio.to_thread(_metadata, path, clean):
                return await _inspect(path, lease, clean, diff)
        except (OSError, RuntimeError, ValueError):
            pass
        return "Git недоступен · метаданные не подтверждены"


async def _inspect(path: Path, lease: WorkspaceLease, clean: Path, diff: bool) -> str:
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
        ".codex-work/**",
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
        cwd=lease.checked_cwd(path),
        env={
            "GIT_DIR": str(clean),
            "GIT_WORK_TREE": ".",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "",
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        },
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    if not (proc.stdout):
        raise RuntimeError("Git stdout unavailable")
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
