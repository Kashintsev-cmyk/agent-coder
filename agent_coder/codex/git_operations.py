"""Explicit local Git operations under a verified workspace lease."""

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import signal
from contextlib import suppress
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_coder.codex.changes import LIMIT, _metadata
from agent_coder.workspace_lock import WorkspaceLease, git_layout, spawn

SECRET_PATTERNS = (
    ".env*",
    "auth.json",
    "*.pem",
    "*.key",
    "*.p12",
    "id_rsa*",
    "*credential*",
    "*secret*",
    "*token*",
    ".codex",
)


def secret_path(name: str) -> bool:
    return any(
        fnmatchcase(part.lower(), pattern)
        for part in Path(name).parts
        for pattern in SECRET_PATTERNS
    )


def stage_paths(path: Path, files: list[str]) -> None:
    if not 1 <= len(files) <= 50:
        raise ValueError("Укажи от 1 до 50 отдельных файлов")
    for name in files:
        candidate = Path(name)
        full = path / candidate
        if (
            not name
            or candidate.is_absolute()
            or ".." in candidate.parts
            or ".git" in candidate.parts
            or secret_path(name)
            or any(ord(c) < 32 for c in name)
            or full.is_dir()
            or not full.resolve().is_relative_to(path)
        ):
            raise ValueError("Недопустимый путь для Git add")


async def run_git(
    path: Path,
    lease: WorkspaceLease,
    gitdir: Path,
    *args: str,
    index: Path | None = None,
    worktree: Path | None = None,
    missing_ok: bool = False,
) -> bytes:
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "GIT_DIR": str(gitdir),
        "GIT_WORK_TREE": str(worktree or path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_LITERAL_PATHSPECS": "1",
    }
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    env.update(
        GIT_AUTHOR_NAME="Agent Coder",
        GIT_AUTHOR_EMAIL="agent-coder@localhost",
        GIT_COMMITTER_NAME="Agent Coder",
        GIT_COMMITTER_EMAIL="agent-coder@localhost",
    )

    proc = await spawn(
        "/usr/bin/git",
        "--no-pager",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "maintenance.auto=false",
        "-c",
        "gc.auto=0",
        "-c",
        "submodule.recurse=false",
        *args,
        lease=lease,
        cwd=lease.checked_cwd(path),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    if not (proc.stdout is not None):
        raise RuntimeError("Git stdout unavailable")
    result = bytearray()
    try:
        async with asyncio.timeout(60):
            while chunk := await proc.stdout.read(16384):
                result.extend(chunk)
                if len(result) > LIMIT:
                    raise RuntimeError("Git output limit")
            code = await proc.wait()
            if code == 1 and missing_ok:
                return b""
            if code:
                raise RuntimeError("Git command failed; details via SSH")
        return bytes(result)
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.communicate()


def stage_digest(path: Path, files: list[str]) -> str:
    digest = hashlib.sha256()
    total = 0
    for name in files:
        digest.update(name.encode("utf-8") + b"\\0")
        target = path / name
        if target.resolve() != target or target.is_symlink():
            raise ValueError("Символические ссылки — только через SSH")
        if not target.exists():
            digest.update(b"deleted\\0")
            continue
        if not target.is_file():
            raise ValueError("Нужен обычный файл")
        digest.update(str(target.stat().st_mode).encode() + b"\\0")
        with target.open("rb") as stream:
            while chunk := stream.read(65536):
                total += len(chunk)
                if total > 64 * 1024 * 1024:
                    raise ValueError("Лимит Git add: 64 МиБ")
                digest.update(chunk)
        digest.update(b"\\0")
    return digest.hexdigest()


def index_digest(index: Path) -> str:
    if not os.path.lexists(index):
        return "absent"
    if (
        index.is_symlink()
        or not index.is_file()
        or index.stat().st_size > 64 * 1024 * 1024
    ):
        raise RuntimeError("Invalid Git index")
    return hashlib.sha256(index.read_bytes()).hexdigest()


def register_worktree(clean: Path, common: Path, target: Path) -> None:
    """Transfer metadata generated with isolated Git configuration."""
    marker = target / ".git"
    if marker.is_symlink() or marker.resolve() != marker:
        raise RuntimeError("Invalid new Git marker")
    raw = marker.read_text().strip()
    if not raw.startswith("gitdir: "):
        raise RuntimeError("Invalid new Git marker")

    source = Path(raw.removeprefix("gitdir: ")).resolve(strict=True)
    if source.parent != clean / "worktrees":
        raise RuntimeError("Invalid new worktree metadata")

    area = common / "worktrees"
    area.mkdir(exist_ok=True)
    if area.is_symlink() or not area.is_dir():
        raise RuntimeError("Invalid worktree metadata directory")

    dest = area / (target.name + "-" + secrets.token_hex(6))
    shutil.copytree(source, dest)

    fd = os.open(marker, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
    with os.fdopen(fd, "w") as stream:
        stream.write(f"gitdir: {dest}\n")


async def operation(
    path: Path,
    lease: WorkspaceLease,
    kind: str,
    args: list[str],
    *,
    expected: str | None = None,
) -> tuple[str, str]:
    """Preview or execute after confirmation of the repository fingerprint."""
    lease.checked_cwd(path)
    layout = git_layout(path)
    if layout is None or path != lease.root:
        raise RuntimeError("Нужен корень Git")

    private, common = layout
    index = private / "index"

    if any(
        os.path.lexists(private / name)
        for name in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-apply",
            "rebase-merge",
            "sequencer",
        )
    ):
        raise RuntimeError("Сначала закончи текущую Git-операцию")

    with TemporaryDirectory() as tmp:
        clean = Path(tmp)

        if not await asyncio.to_thread(_metadata, path, clean):
            raise RuntimeError("Git metadata not verified")

        head = (
            (
                await run_git(
                    path,
                    lease,
                    clean,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    "HEAD",
                    missing_ok=True,
                )
            )
            .decode()
            .strip()
        )

        if head and not re.fullmatch(r"[0-9a-f]{40}", head):
            raise RuntimeError("Unsupported Git HEAD")

        head_digest = hashlib.sha256((clean / "HEAD").read_bytes()).hexdigest()
        fingerprint = ":".join((head, head_digest, index_digest(index)))

        if kind == "stage":
            stage_paths(path, args)
            fingerprint += ":" + await asyncio.to_thread(stage_digest, path, args)

        if expected is not None and fingerprint != expected:
            raise RuntimeError(
                "HEAD или индекс изменились либо изменены файлы. Повтори команду."
            )

        if kind == "stage":
            stage_paths(path, args)
            attrs = await run_git(
                path,
                lease,
                clean,
                "check-attr",
                "-z",
                "filter",
                "working-tree-encoding",
                "--",
                *args,
            )
            if any(
                value not in {b"unspecified", b"unset"}
                for value in attrs.rstrip(b"\0").split(b"\0")[2::3]
            ):
                raise RuntimeError(
                    "Файлы с Git-фильтрами или кодировкой — только через SSH"
                )

            if expected is not None:
                await run_git(path, lease, clean, "add", "--", *args, index=index)
            return fingerprint, "Git add:\n" + "\n".join(args)

        if kind == "commit":
            if len(args) != 1 or not args[0].strip() or len(args[0]) > 200:
                raise ValueError("Укажи сообщение коммита до 200 символов")

            branch = (
                (await run_git(path, lease, clean, "symbolic-ref", "HEAD"))
                .decode()
                .strip()
            )

            if not branch.startswith("refs/heads/"):
                raise RuntimeError("Нужна локальная ветка")

            names = await run_git(
                path,
                lease,
                clean,
                "diff",
                "--cached",
                "--name-only",
                "--no-renames",
                "-z",
                "--",
            )
            files = names.decode("utf-8").rstrip("\0").split("\0") if names else []

            if not files or any(secret_path(name) for name in files):
                raise RuntimeError("Индекс пуст или содержит потенциальные секреты")

            if expected is not None:
                tree = (
                    (await run_git(path, lease, clean, "write-tree", index=index))
                    .decode()
                    .strip()
                )

                commit = (
                    (
                        await run_git(
                            path,
                            lease,
                            clean,
                            "commit-tree",
                            tree,
                            *(["-p", head] if head else []),
                            "--no-gpg-sign",
                            "-m",
                            args[0],
                        )
                    )
                    .decode()
                    .strip()
                )

                await run_git(
                    path, lease, clean, "update-ref", branch, commit, head or "0" * 40
                )
                return fingerprint, "Создан commit " + commit

            return fingerprint, "Commit: " + args[0] + "\n" + "\n".join(files)

        if kind != "worktree" or len(args) != 2:
            raise ValueError("Укажи имя worktree и новую ветку")

        if not head:
            raise ValueError("Сначала создай первый commit")

        name, branch = args
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", name
        ) or branch.startswith("-"):
            raise ValueError("Некорректное имя")

        await run_git(path, lease, clean, "check-ref-format", "refs/heads/" + branch)

        target = path.parent / name
        if os.path.lexists(target):
            raise ValueError("Каталог уже существует")

        if expected is not None:
            await run_git(
                path,
                lease,
                clean,
                "worktree",
                "add",
                "--no-checkout",
                "--no-track",
                "-b",
                branch,
                str(target),
                head,
            )
            register_worktree(clean, common, target)
            created = git_layout(target)
            if created is None or created[1] != common:
                raise RuntimeError("Worktree создан, но метаданные не подтверждены")

            with TemporaryDirectory() as new_tmp:
                new_clean = Path(new_tmp)
                if not await asyncio.to_thread(_metadata, target, new_clean):
                    raise RuntimeError(
                        "Worktree создан без checkout; проверь через SSH"
                    )
                await run_git(
                    path,
                    lease,
                    new_clean,
                    "read-tree",
                    "--reset",
                    "-u",
                    head,
                    index=created[0] / "index",
                    worktree=target,
                )

        return fingerprint, f"Worktree: {target}\nВетка: {branch}"
