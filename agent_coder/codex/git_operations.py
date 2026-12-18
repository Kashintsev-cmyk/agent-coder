"""Explicit local Git operations under a verified workspace lease."""

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import signal
import stat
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
    ".codex-work",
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
    ssh: bool = False,
    bundle_fetch: bool = False,
) -> bytes:
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "GIT_DIR": str(gitdir),
        "GIT_WORK_TREE": str(worktree or path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "ssh" if ssh else "",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_LITERAL_PATHSPECS": "1",
    }
    if bundle_fetch:
        if ssh or not args or args[0] != "fetch":
            raise ValueError("Invalid bundle operation")
        env["GIT_ALLOW_PROTOCOL"] = "file"
    if ssh:
        if not args or args[0] not in {"ls-remote", "push"}:
            raise ValueError("Network operation not allowed")
        env.update(
            GIT_SSH_VARIANT="ssh",
            GIT_SSH_COMMAND=(
                "/usr/bin/ssh -F /dev/null -o BatchMode=yes "
                "-o StrictHostKeyChecking=yes -o UpdateHostKeys=no "
                "-o ConnectTimeout=10 -o ClearAllForwardings=yes "
                "-o ForwardAgent=no -o PermitLocalCommand=no "
                "-o IdentityAgent=none"
            ),
        )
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
        "--no-optional-locks",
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

        if kind == "push":
            return await push_operation(
                path, lease, clean, common, args, head, fingerprint, expected
            )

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

        if kind == "isolate":
            return await clone_operation(
                path, lease, clean, args, head, fingerprint, expected
            )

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


async def clone_operation(
    path: Path,
    lease: WorkspaceLease,
    clean: Path,
    args: list[str],
    head: str,
    fingerprint: str,
    expected: str | None,
) -> tuple[str, str]:
    """Copy only committed HEAD and its history, without source configuration."""
    from agent_coder.workspace_env import sensitive_data_path

    if len(args) != 2 or not head:
        raise ValueError("Формат: /isolate <имя> <новая-ветка>; нужен HEAD")
    name, branch = args
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", name) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", branch
    ):
        raise ValueError("Некорректное имя или ветка")
    if branch in {"main", "master"}:
        raise ValueError("Для независимой копии нужна ветка разработки")
    ref = "refs/heads/" + branch
    await run_git(path, lease, clean, "check-ref-format", ref)
    target = path.parent / name
    if os.path.lexists(target):
        raise ValueError("Каталог уже существует")
    # No symlinks, gitlinks or known secret/data paths in initial checkout.
    tree = await run_git(path, lease, clean, "ls-tree", "-r", "-z", head)
    for item in tree.split(b"\0"):
        if not item:
            continue
        meta, raw = item.split(b"\t", 1)
        filename = raw.decode("utf-8")
        if (
            meta.split(b" ", 1)[0] not in {b"100644", b"100755"}
            or sensitive_data_path(filename)
            or any(ord(char) < 32 or ord(char) == 127 for char in filename)
        ):
            raise ValueError(
                "HEAD содержит ссылки, submodule или потенциальные секреты/БД"
            )
    if expected is not None:
        # Git bundle transfers reachable objects, not local config, hooks,
        # reflogs, other branches, untracked data or hardlinks.
        bundle = clean / "source.bundle"
        await run_git(path, lease, clean, "bundle", "create", str(bundle), "HEAD")
        # Hidden staging directory on the same filesystem as the final target.
        # Publish only a complete clone; renameat2 never replaces an existing dir.
        with TemporaryDirectory(prefix=".agent-clone-", dir=path.parent) as tmp:
            stage = Path(tmp)
            gitdir = stage / ".git"
            await run_git(
                path,
                lease,
                gitdir,
                "init",
                "--template=",
                "--initial-branch=" + branch,
                worktree=stage,
            )
            await run_git(
                path,
                lease,
                gitdir,
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-write-fetch-head",
                "--",
                str(bundle),
                "HEAD",
                worktree=stage,
                bundle_fetch=True,
            )
            await run_git(
                path, lease, gitdir, "update-ref", ref, head, "0" * 40, worktree=stage
            )
            await run_git(
                path, lease, gitdir, "read-tree", "--reset", "-u", head, worktree=stage
            )
            layout = git_layout(stage)
            if layout != (gitdir, gitdir):
                raise RuntimeError("Независимый Git не подтверждён")
            lease.checked_cwd(path)
            rename_no_replace(stage, target)
    return fingerprint, (
        f"Изолированный clone: {target}\nВетка: {branch}\nHEAD: {head}\n"
        "Только закоммиченная история HEAD, без локальных данных, .venv и origin. "
        "Секреты в содержимом или истории автоматически не гарантированно исключены. "
        "Подтверждение создаёт и выбирает новую сессию, разрешает ей "
        "офлайн-проверки и локальные checkpoints. Сеть, push и merge не разрешаются."
    )


def rename_no_replace(source: Path, target: Path) -> None:
    """Linux atomic publication, fail closed when unsupported."""
    import ctypes

    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise RuntimeError("renameat2 unavailable")
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), target)


async def local_checkpoint(
    path: Path, lease: WorkspaceLease, files: list[str], message: str
) -> str:
    """Explicitly opted-in clone only; no preexisting staged edits, no push."""
    from agent_coder.isolated_tests import check_allowed
    from agent_coder.workspace_env import sensitive_data_path

    if not check_allowed(path, True):
        raise ValueError("Autonomous checkpoint not enabled for this workspace")
    if git_layout(path) != (path / ".git", path / ".git"):
        raise ValueError("Checkpoint requires independent Git")
    if not isinstance(message, str) or not message.strip() or len(message) > 200:
        raise ValueError("Invalid commit message")
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        raise ValueError("Invalid files")
    if any(sensitive_data_path(item) for item in files):
        raise ValueError("Potentially sensitive data path")
    stage_paths(path, files)
    with TemporaryDirectory() as tmp:
        clean = Path(tmp)
        lease.checked_cwd(path)
        if not await asyncio.to_thread(_metadata, path, clean):
            raise ValueError("Git metadata not verified")
        branch = (
            (await run_git(path, lease, clean, "symbolic-ref", "HEAD")).decode().strip()
        )
        if not branch.startswith("refs/heads/") or branch in {
            "refs/heads/main",
            "refs/heads/master",
        }:
            raise ValueError("Checkpoint requires non-production branch")
        changes = await run_git(
            path, lease, clean, "diff", "--cached", "--name-only", "-z"
        )
        if changes:
            raise ValueError("Index already contains staged changes; review manually")
    token, _ = await operation(path, lease, "stage", files)
    await operation(path, lease, "stage", files, expected=token)
    token, _ = await operation(path, lease, "commit", [message])
    _, result = await operation(path, lease, "commit", [message], expected=token)
    return result


REVIEW_PUSH = re.compile(r"review/agent-[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def github_origin(value: str) -> str:
    """Accept only a literal GitHub SSH repository, without option injection."""
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com/)"
        r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})",
        value,
        flags=re.ASCII,
    )
    if match is None:
        raise ValueError("Push поддерживает только SSH origin на github.com")
    owner, repo = match.groups()
    repo = repo.removesuffix(".git")
    if repo in {"", ".", ".."}:
        raise ValueError("Некорректный репозиторий GitHub")
    return f"git@github.com:{owner}/{repo}.git"


def snapshot_config(common: Path, clean: Path) -> Path:
    """Read a bounded regular file; never install repository config in Git."""
    fd = os.open(common / "config", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
            raise ValueError("Некорректная конфигурация origin")
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Некорректная конфигурация origin")
    target = clean / "origin-config.snapshot"
    target.write_bytes(data)
    return target


async def push_destination(
    path: Path, lease: WorkspaceLease, clean: Path, common: Path
) -> str:
    config_file = await asyncio.to_thread(snapshot_config, common, clean)

    async def values(key: str) -> list[str]:
        output = await run_git(
            path,
            lease,
            clean,
            "config",
            "--file",
            str(config_file),
            "--no-includes",
            "--null",
            "--get-all",
            key,
            missing_ok=True,
        )
        if not output:
            return []
        if not output.endswith(b"\0"):
            raise ValueError("Некорректная конфигурация origin")
        return output[:-1].decode("utf-8").split("\0")

    urls = await values("remote.origin.url")
    if len(urls) != 1:
        raise ValueError("Нужен единственный SSH URL origin")
    url = github_origin(urls[0])
    pushurls = await values("remote.origin.pushurl")
    if pushurls and (len(pushurls) != 1 or github_origin(pushurls[0]) != url):
        raise ValueError("Отдельный или неоднозначный pushurl — только через SSH")
    return url


async def remote_head(
    path: Path, lease: WorkspaceLease, clean: Path, url: str, branch: str
) -> str:
    output = await run_git(
        path, lease, clean, "ls-remote", "--refs", "--", url, branch, ssh=True
    )
    if not output:
        return ""
    parts = output.decode("ascii").rstrip("\n").split("\t")
    if (
        len(parts) != 2
        or parts[1] != branch
        or not re.fullmatch(r"[0-9a-f]{40}", parts[0])
    ):
        raise RuntimeError("Неожиданный ответ удалённого Git")
    return parts[0]


async def push_operation(
    path: Path,
    lease: WorkspaceLease,
    clean: Path,
    common: Path,
    args: list[str],
    head: str,
    fingerprint: str,
    expected: str | None,
) -> tuple[str, str]:
    if args:
        # Единственное исключение: review-ветка режима «под ключ».
        if len(args) != 1 or not REVIEW_PUSH.fullmatch(args[0]):
            raise ValueError("Используй /push без аргументов")
        branch = "refs/heads/" + args[0]
        await run_git(path, lease, clean, "check-ref-format", branch)
        head = (
            (
                await run_git(
                    path,
                    lease,
                    clean,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    branch + "^{commit}",
                    missing_ok=True,
                )
            )
            .decode()
            .strip()
        )
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise ValueError("Review-ветка не найдена")
    else:
        if not head:
            raise ValueError("Сначала создай commit")
        branch = (
            (await run_git(path, lease, clean, "symbolic-ref", "HEAD")).decode().strip()
        )
    if not re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", branch):
        raise ValueError("Нужна обычная локальная ветка")
    await run_git(path, lease, clean, "check-ref-format", branch)
    url = await push_destination(path, lease, clean, common)
    old = await remote_head(path, lease, clean, url, branch)
    token = hashlib.sha256(
        "\0".join((fingerprint, url, branch, head, old)).encode()
    ).hexdigest()
    if expected is not None and expected != token:
        raise RuntimeError(
            "HEAD, индекс, origin или удалённая ветка изменились. Повтори /push"
        )

    if old == head:
        return token, f"Ветка уже синхронизирована: {url}\n{branch}\n{head}"

    if old:
        base = (
            (
                await run_git(
                    path, lease, clean, "merge-base", old, head, missing_ok=True
                )
            )
            .decode()
            .strip()
        )
        if base != old:
            raise RuntimeError(
                "Не fast-forward или удалённый commit отсутствует локально. Проверь через SSH."
            )

    range_args = [head, "^" + old] if old else [head]
    count = (
        (await run_git(path, lease, clean, "rev-list", "--count", *range_args))
        .decode()
        .strip()
    )
    names = await run_git(
        path,
        lease,
        clean,
        "log",
        "--format=",
        "--name-only",
        "-z",
        "--root",
        "-m",
        "--no-renames",
        *range_args,
    )
    files = sorted({name for name in names.decode("utf-8").split("\0") if name})
    if any(
        secret_path(name) or any(ord(c) < 32 or ord(c) == 127 for c in name)
        for name in files
    ):
        raise ValueError(
            "Исходящие коммиты содержат потенциально секретные или небезопасные пути"
        )
    if expected is not None:
        # The refspec uses the confirmed object, not a mutable local branch.
        await run_git(
            path,
            lease,
            clean,
            "push",
            "--porcelain",
            "--no-force",
            "--no-follow-tags",
            "--no-verify",
            "--recurse-submodules=no",
            "--",
            url,
            f"{head}:{branch}",
            ssh=True,
        )
        return token, f"Push выполнен: {url}\n{branch}\n{head}"

    shown = "\n".join(files[:12])
    if len(files) > 12:
        shown += f"\n… ещё {len(files) - 12} путей"
    return token, (
        f"Push в {url}\nВетка: {branch}\nCommit: {head}\n"
        f"Удалённый HEAD: {old or 'новая ветка'}\n"
        f"Коммитов: {count}; путей: {len(files)}\n{shown}\n"
        "Отправляется история коммитов, не незакоммиченные файлы. "
        "Проверка имён файлов не гарантирует отсутствие секретов в содержимом."
    )
