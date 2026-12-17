"""Import a reviewed fast-forward into a NEW review ref, never checkout or push."""

import asyncio
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_coder.codex.changes import _metadata
from agent_coder.codex.git_operations import index_digest, run_git, secret_path
from agent_coder.workspace_env import sensitive_data_path
from agent_coder.workspace_lock import (
    WorkspaceLease,
    acquire,
    directory_key,
    git_layout,
)

_IN_PROGRESS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
)


def review_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise ValueError("Имя review-ветки: 1–64 буквы, цифры, точки, дефисы")
    return "refs/heads/review/" + name


def sibling(source: Path, name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", name):
        raise ValueError("Укажи имя соседней копии без пути")
    target = source.parent / name
    if target == source or target.resolve(strict=True) != target or not target.is_dir():
        raise ValueError("Нужен другой независимый clone")
    return target


def _gitdir(path: Path) -> Path:
    private = path / ".git"
    if git_layout(path) != (private, private):
        raise ValueError("Интеграция поддерживает только независимые репозитории")
    if any(os.path.lexists(private / name) for name in _IN_PROGRESS):
        raise ValueError("Сначала заверши текущую Git-операцию")
    return private


async def _head(path: Path, lease: WorkspaceLease, clean: Path) -> str:
    value = (
        (await run_git(path, lease, clean, "rev-parse", "--verify", "HEAD"))
        .decode()
        .strip()
    )
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Некорректный HEAD")
    return value


async def _branch(path: Path, lease: WorkspaceLease, clean: Path) -> str:
    name = (await run_git(path, lease, clean, "symbolic-ref", "HEAD")).decode().strip()
    if not name.startswith("refs/heads/"):
        raise ValueError("Нужна обычная локальная ветка")
    return name


async def _available(path: Path, lease: WorkspaceLease, clean: Path, ref: str) -> None:
    await run_git(path, lease, clean, "check-ref-format", ref)
    # Check dangling symbolic refs as well as loose and packed branches.
    if os.path.lexists(path / ".git" / ref) or await run_git(
        path, lease, clean, "for-each-ref", "--format=%(refname)", ref
    ):
        raise ValueError("Review-ветка уже существует; выбери новое имя")
    # A linked worktree can have an unborn branch. Never activate it indirectly.
    worktrees = path / ".git/worktrees"
    if os.path.lexists(worktrees):
        if worktrees.is_symlink() or not worktrees.is_dir():
            raise ValueError("Некорректные worktree metadata")
        for entry in worktrees.iterdir():
            marker = entry / "HEAD"
            if (
                entry.is_symlink()
                or not entry.is_dir()
                or marker.is_symlink()
                or not marker.is_file()
                or marker.stat().st_size > 4096
            ):
                raise ValueError("Некорректные worktree metadata")
            if marker.read_text().strip() == "ref: " + ref:
                raise ValueError("Review-ветка уже выбрана в другом worktree")


def _validate_tree(tree: bytes) -> None:
    for item in tree.split(b"\0"):
        if not item:
            continue
        meta, raw = item.split(b"\t", 1)
        name = raw.decode("utf-8")
        if (
            meta.split(b" ", 1)[0] not in {b"100644", b"100755"}
            or sensitive_data_path(name)
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
        ):
            raise ValueError(
                "В HEAD копии есть links, submodule либо чувствительные пути"
            )


def _read_head_file(gitdir: Path) -> bytes:
    fd = os.open(gitdir / "HEAD", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise ValueError("Некорректный HEAD")
        value = stream.read(4097)
    if len(value) > 4096:
        raise ValueError("Некорректный HEAD")
    return value


async def _locked_integration(
    source: Path,
    source_lease: WorkspaceLease,
    clone: Path,
    clone_lease: WorkspaceLease,
    ref: str,
    expected: str | None,
) -> tuple[str, str]:
    source_git = _gitdir(source)
    clone_git = _gitdir(clone)
    source_key = directory_key(source_git)
    clone_key = directory_key(clone_git)
    source_lease.checked_cwd(source)
    clone_lease.checked_cwd(clone)
    with TemporaryDirectory() as first, TemporaryDirectory() as second:
        dst, src = Path(first), Path(second)
        if not await asyncio.to_thread(_metadata, source, dst):
            raise ValueError("Исходный Git не подтверждён")
        if not await asyncio.to_thread(_metadata, clone, src):
            raise ValueError("Git копии не подтверждён")
        base = await _head(source, source_lease, dst)
        tip = await _head(clone, clone_lease, src)
        source_branch = await _branch(source, source_lease, dst)
        clone_branch = await _branch(clone, clone_lease, src)
        if clone_branch in {"refs/heads/main", "refs/heads/master"}:
            raise ValueError("Нужна ветка разработки в копии")
        if base == tip:
            raise ValueError("Нет новых коммитов")
        await _available(source, source_lease, dst, ref)
        try:
            ancestor = (
                (
                    await run_git(
                        clone,
                        clone_lease,
                        src,
                        "merge-base",
                        base,
                        tip,
                        missing_ok=True,
                    )
                )
                .decode()
                .strip()
            )
        except RuntimeError as exc:
            raise ValueError(
                "Исходный HEAD отсутствует в копии; нужна ручная интеграция"
            ) from exc
        if ancestor != base:
            raise ValueError(
                "Ветки разошлись; автоматический merge конфликтов запрещён"
            )
        # Refuse tracked edits. Untracked files are explicitly not imported.
        for flags in ([], ["--cached"]):
            if await run_git(
                clone,
                clone_lease,
                src,
                "diff",
                *flags,
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                "-z",
                "--",
            ):
                raise ValueError("В копии остались незакоммиченные отслеживаемые файлы")
        tree = await run_git(clone, clone_lease, src, "ls-tree", "-r", "-z", tip)
        _validate_tree(tree)
        raw = await run_git(
            clone,
            clone_lease,
            src,
            "log",
            "--format=",
            "--name-only",
            "-z",
            "--root",
            "-m",
            "--no-renames",
            tip,
            "^" + base,
        )
        names = sorted({name for name in raw.decode("utf-8").split("\0") if name})
        if any(
            secret_path(name)
            or sensitive_data_path(name)
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            for name in names
        ):
            raise ValueError("Новые коммиты содержат потенциально секретные пути")
        source_index = index_digest(source_git / "index")
        clone_index = index_digest(clone_git / "index")
        token = hashlib.sha256(
            json.dumps(
                [
                    str(source),
                    directory_key(source),
                    source_key,
                    source_branch,
                    base,
                    str(clone),
                    directory_key(clone),
                    clone_key,
                    clone_branch,
                    tip,
                    source_index,
                    clone_index,
                    ref,
                ],
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if expected is not None and expected != token:
            raise ValueError(
                "HEAD, индекс, рабочая копия или ветка изменились; повтори /integrate"
            )
        if expected is not None:
            # Only on confirmation: transfer the committed history, without
            # repository config/remote/hooks/checkout and with no destination ref.
            bundle = src / "review.bundle"
            await run_git(
                clone, clone_lease, src, "bundle", "create", str(bundle), "HEAD"
            )
            heads = await run_git(
                clone, clone_lease, src, "bundle", "list-heads", str(bundle), "HEAD"
            )
            if heads.decode().strip() != f"{tip} HEAD":
                raise ValueError("HEAD копии изменился")
            await run_git(
                source,
                source_lease,
                dst,
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-write-fetch-head",
                "--",
                str(bundle),
                "HEAD",
                bundle_fetch=True,
            )
            source_lease.checked_cwd(source)
            clone_lease.checked_cwd(clone)
            if (
                directory_key(_gitdir(source)) != source_key
                or directory_key(_gitdir(clone)) != clone_key
                or index_digest(source_git / "index") != source_index
                or index_digest(clone_git / "index") != clone_index
                or _read_head_file(source_git) != _read_head_file(dst)
                or await _head(source, source_lease, dst) != base
                or _read_head_file(clone_git) != _read_head_file(src)
                or await _head(clone, clone_lease, src) != tip
            ):
                raise ValueError("HEAD изменился; review-ветка не создана")
            await _available(source, source_lease, dst, ref)
            # Compare-and-create: an existing branch cannot be overwritten.
            await run_git(
                source,
                source_lease,
                dst,
                "update-ref",
                "--no-deref",
                ref,
                tip,
                "0" * 40,
            )
            return token, (
                f"✅ В {source.name} создана {ref.removeprefix('refs/heads/')}\n"
                f"Commit: {tip}\nТекущая ветка и файлы не изменены. Push/merge — отдельно."
            )
        shown = "\n".join(names[:12])
        if len(names) > 12:
            shown += f"\n… ещё {len(names) - 12} путей"
        return token, (
            f"Источник: {clone.name} / {clone_branch}\nHEAD: {tip}\n"
            f"Назначение: {source.name} / {ref}\nБаза: {base}\n"
            f"Изменённых путей: {len(names)}\n{shown}\n"
            "Только новая review-ветка; без checkout, merge текущей ветки и push. "
            "Незакоммиченные/неотслеживаемые файлы не переносятся."
        )


async def integrate(
    source: Path,
    lease: WorkspaceLease,
    args: list[str],
    *,
    expected: str | None = None,
) -> tuple[str, str]:
    if len(args) != 2:
        raise ValueError("Формат: /integrate <имя-копии> <имя-review>")
    clone = sibling(source, args[0])
    ref = review_name(args[1])
    # Both roots must be independent before the second lock; acquire is fail-fast.
    _gitdir(source)
    _gitdir(clone)
    other = await acquire(clone)
    try:
        return await _locked_integration(source, lease, clone, other, ref, expected)
    finally:
        other.release()
