"""Snapshot, diff, commit and rollback of one agent task.

A snapshot is a Git commit outside any branch, kept by refs/agent-coder/…
It never touches the user's index. Paths ignored when the task started are
recorded in the snapshot: if the agent edits .gitignore, existing local data
does not become "added" and therefore cannot be deleted by a rollback.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_coder.git.changes import _metadata
from agent_coder.git.operations import EMPTY_TREE, run_git
from agent_coder.workspace_env import sensitive_data_path
from agent_coder.workspace_lock import WorkspaceLease, git_layout

MAX_NEW_FILE = 20 * 1024 * 1024
MAX_LIST = 16 * 1024 * 1024
MAX_BLOB = 512 * 1024 * 1024
MAX_DIFF = 256 * 1024
_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BUSY = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
)


class ChangesConflict(RuntimeError):
    """Files changed after the task; nothing was modified."""

    def __init__(self, files: list[str]):
        super().__init__("Файлы изменились после задачи: " + ", ".join(files[:20]))
        self.files = files


@dataclass(frozen=True)
class Snapshot:
    commit: str
    tree: str
    ignored: tuple[str, ...]


@dataclass(frozen=True)
class Changes:
    files: list[str]
    diff: str
    truncated: bool
    dirty_before: list[str]  # commit will also include the user's earlier edits
    skipped: list[str]  # new files too large to track


@dataclass(frozen=True)
class _Entry:
    mode: str
    blob: str


class _Repo:
    def __init__(self, path: Path, lease: WorkspaceLease, clean: Path, private: Path):
        self.path = path
        self.lease = lease
        self.clean = clean
        self.private = private
        self.temp_index = clean / "agent-index"

    async def git(self, *args: str, **options) -> bytes:
        return await run_git(self.path, self.lease, self.clean, *args, **options)

    async def text(self, *args: str, **options) -> str:
        return (await self.git(*args, **options)).decode().strip()

    async def head(self) -> str:
        return await self.text(
            "rev-parse", "--verify", "--quiet", "HEAD", missing_ok=True
        )


@asynccontextmanager
async def _open(path: Path, lease: WorkspaceLease) -> AsyncIterator[_Repo]:
    lease.checked_cwd(path)
    layout = git_layout(path)
    if layout is None or path != lease.root:
        raise ValueError("Нужен корень Git-проекта")
    with TemporaryDirectory() as tmp:
        clean = Path(tmp)
        if not await asyncio.to_thread(_metadata, path, clean):
            raise RuntimeError("Git metadata not verified")
        exclude = layout[1] / "info" / "exclude"
        if exclude.is_file() and not exclude.is_symlink():
            (clean / "info").mkdir()
            (clean / "info" / "exclude").write_bytes(exclude.read_bytes())
        yield _Repo(path, lease, clean, layout[0])


def _names(raw: bytes) -> list[str]:
    return [os.fsdecode(item) for item in raw.split(b"\0") if item]


def _pack(names: list[str]) -> bytes:
    return b"".join(os.fsencode(name) + b"\0" for name in names)


def _is_ignored(name: str, ignored: tuple[str, ...]) -> bool:
    return any(
        name == item or (item.endswith("/") and name.startswith(item))
        for item in ignored
    )


def _parent_is_real(root: Path, name: str) -> bool:
    """Every parent component is a real directory, not a symlink."""
    current = root
    for part in Path(name).parts[:-1]:
        current /= part
        if current.is_symlink() or not current.is_dir():
            return False
    return True


def _classify(
    root: Path, names: list[str], tracked: set[str], ignored: tuple[str, ...]
) -> tuple[list[str], list[str], list[str]]:
    """Return (present, missing, too large)."""
    present, missing, large = [], [], []
    for name in names:
        known = name in tracked
        if name.endswith("/") or sensitive_data_path(name):
            continue
        if not known and _is_ignored(name, ignored):
            continue
        try:
            info = (root / name).lstat() if _parent_is_real(root, name) else None
        except (FileNotFoundError, NotADirectoryError):
            info = None
        if info is None or not (
            stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
        ):
            if known:
                missing.append(name)
        elif not known and info.st_size > MAX_NEW_FILE:
            large.append(name)
        else:
            present.append(name)
    return present, missing, large


async def _entries(repo: _Repo, tree: str) -> dict[str, _Entry]:
    raw = await repo.git("ls-tree", "-r", "-z", "--full-tree", tree, limit=MAX_LIST)
    result = {}
    for item in _names(raw):
        meta, name = item.split("\t", 1)
        mode, _, blob = meta.split(" ")
        result[name] = _Entry(mode, blob)
    return result


async def _write_tree(
    repo: _Repo, start: str, ignored: tuple[str, ...] | None
) -> tuple[str, tuple[str, ...], list[str]]:
    index = repo.temp_index
    index.unlink(missing_ok=True)
    await repo.git("read-tree", start, index=index)
    links = {n for n, e in (await _entries(repo, start)).items() if e.mode == "160000"}
    if ignored is None:
        raw = await repo.git(
            "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
            "--directory", index=index, limit=MAX_LIST,
        )  # fmt: skip
        ignored = tuple(_names(raw))
    tracked = (
        set(_names(await repo.git("ls-files", "-z", index=index, limit=MAX_LIST)))
        - links
    )
    others = _names(
        await repo.git(
            "ls-files",
            "-z",
            "--others",
            "--exclude-standard",
            index=index,
            limit=MAX_LIST,
        )  # fmt: skip
    )
    present, missing, large = await asyncio.to_thread(
        _classify, repo.path, sorted(tracked | set(others)), tracked, ignored
    )
    for options, names in (
        (("--force-remove",), missing),
        (("--add", "--replace"), present),
    ):
        if names:
            await repo.git(
                "update-index", *options, "-z", "--stdin",
                index=index, stdin=_pack(names), raw_content=True,
            )  # fmt: skip
    return await repo.text("write-tree", index=index), ignored, large


async def take_snapshot(
    path: Path, lease: WorkspaceLease, key: str, *, base: Snapshot | None = None
) -> tuple[Snapshot, list[str]]:
    """Record the working tree. `base` is the snapshot that opened the task."""
    if not _KEY.fullmatch(key):
        raise ValueError("Invalid snapshot key")
    async with _open(path, lease) as repo:
        start = base.tree if base else (await repo.head()) or EMPTY_TREE
        tree, ignored, large = await _write_tree(
            repo, start, base.ignored if base else None
        )
        if base is None:
            # Large local files present before the task are the user's data.
            ignored, large = (*ignored, *large), []
        message = json.dumps({"ignored": ignored}).encode()
        commit = await repo.text("commit-tree", tree, "-F", "-", stdin=message)
        await repo.git("update-ref", f"refs/agent-coder/{key}", commit)
        return Snapshot(commit, tree, ignored), large


async def load_snapshot(path: Path, lease: WorkspaceLease, commit: str) -> Snapshot:
    """Restore a snapshot after a restart from its commit id."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid snapshot id")
    async with _open(path, lease) as repo:
        tree = await repo.text("rev-parse", "--verify", commit + "^{tree}")
        raw = await repo.git("cat-file", "commit", commit, limit=MAX_LIST)
        ignored = json.loads(raw.split(b"\n\n", 1)[1])["ignored"]
        return Snapshot(commit, tree, tuple(ignored))


async def _changed(repo: _Repo, old: str, new: str) -> list[str]:
    raw = await repo.git(
        "diff-tree", "-r", "-z", "--name-only", "--no-renames", old, new,
        limit=MAX_LIST,
    )  # fmt: skip
    return _names(raw)


async def describe(
    path: Path,
    lease: WorkspaceLease,
    base: Snapshot,
    after: Snapshot,
    skipped: list[str] | None = None,
) -> Changes:
    async with _open(path, lease) as repo:
        files = await _changed(repo, base.tree, after.tree)
        raw = await repo.git(
            "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
            base.tree, after.tree, limit=MAX_DIFF, truncate=True, raw_content=True,
        )  # fmt: skip
        head = (await repo.head()) or EMPTY_TREE
        dirty = set(await _changed(repo, head, base.tree))
        return Changes(
            files,
            raw.decode(errors="replace"),
            len(raw) >= MAX_DIFF,
            [name for name in files if name in dirty],
            skipped or [],
        )


async def _require_unchanged(repo: _Repo, base: Snapshot, after: Snapshot) -> list[str]:
    """Files of the task, if none of them was touched since `after`."""
    files = await _changed(repo, base.tree, after.tree)
    if not files:
        raise ValueError("Задача не изменила файлы")
    current, _, _ = await _write_tree(repo, after.tree, base.ignored)
    moved = set(await _changed(repo, after.tree, current))
    if conflicts := [name for name in files if name in moved]:
        raise ChangesConflict(conflicts)
    return files


async def commit(
    path: Path, lease: WorkspaceLease, base: Snapshot, after: Snapshot, message: str
) -> str:
    """Commit only the task's files; other staged and dirty files stay as they are."""
    message = message.strip()
    if not message or len(message) > 2000 or "\0" in message:
        raise ValueError("Нужно сообщение коммита до 2000 символов")
    async with _open(path, lease) as repo:
        if any(os.path.lexists(repo.private / name) for name in _BUSY):
            raise RuntimeError("Сначала закончи текущую Git-операцию")
        branch = await repo.text("symbolic-ref", "--quiet", "HEAD", missing_ok=True)
        if not branch.startswith("refs/heads/"):
            raise ValueError("Нужна локальная ветка")
        files = await _require_unchanged(repo, base, after)
        attrs = (
            await repo.git(
                "check-attr",
                "-z",
                "--stdin",
                "filter",
                "working-tree-encoding",
                stdin=_pack(files),
                limit=MAX_LIST,
            )  # fmt: skip
        ).split(b"\0")
        if any(value not in {b"unspecified", b"unset"} for value in attrs[2::3]):
            raise RuntimeError("Файлы с Git-фильтрами (LFS) — только через SSH")
        kept = await _entries(repo, after.tree)
        steps = [
            (("--force-remove",), [name for name in files if name not in kept]),
            (("--add", "--replace"), [name for name in files if name in kept]),
        ]

        async def apply(index: Path) -> None:
            for options, names in steps:
                if names:
                    await repo.git(
                        "update-index", *options, "-z", "--stdin",
                        index=index, stdin=_pack(names),
                    )  # fmt: skip

        head = await repo.head()
        index = repo.temp_index
        index.unlink(missing_ok=True)
        await repo.git("read-tree", head or EMPTY_TREE, index=index)
        await apply(index)
        tree = await repo.text("write-tree", index=index)
        old = await repo.text("rev-parse", head + "^{tree}") if head else EMPTY_TREE
        if tree == old:
            raise ValueError("Эти изменения уже в коммите")
        parents = ["-p", head] if head else []
        created = await repo.text(
            "commit-tree", tree, *parents, "--no-gpg-sign", "-F", "-",
            stdin=message.encode(),
        )  # fmt: skip
        await repo.git("update-ref", branch, created, head or "0" * 40)
        real = repo.private / "index"
        if head and not real.exists():
            await repo.git("read-tree", created, index=real)
        else:
            await apply(real)
        return created


def _restore(root: Path, removed: list[str], restored: dict[str, tuple[str, bytes]]):
    for name in removed:
        target = root / name
        target.unlink()
        for parent in target.relative_to(root).parents:
            if parent == Path("."):
                break
            try:
                (root / parent).rmdir()
            except OSError:
                break
    for name, (mode, data) in restored.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not _parent_is_real(root, name):
            raise RuntimeError("Небезопасный путь отката")
        temp = target.with_name(f".agent-coder-{secrets.token_hex(8)}")
        try:
            if mode == "120000":
                temp.symlink_to(os.fsdecode(data))
            else:
                with temp.open("xb") as stream:
                    stream.write(data)
                temp.chmod(0o755 if mode == "100755" else 0o644)
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


async def rollback(
    path: Path, lease: WorkspaceLease, base: Snapshot, after: Snapshot
) -> list[str]:
    """Return the task's files to `base`. Refuse if any was edited since."""
    async with _open(path, lease) as repo:
        files = await _require_unchanged(repo, base, after)
        before, now = await _entries(repo, base.tree), await _entries(repo, after.tree)
        removed = [name for name in files if name not in before]
        gone = set(removed)
        blocked = []
        restored: dict[str, tuple[str, bytes]] = {}
        for name in files:
            if name not in before:
                continue
            target = path / name
            if target.is_dir() and not target.is_symlink():
                left = [
                    item
                    for item in target.rglob("*")
                    if (item.is_symlink() or not item.is_dir())
                    and str(item.relative_to(path)) not in gone
                ]
                if left:
                    blocked.append(name)  # e.g. ignored data in a new directory
            elif (
                name not in now
                and os.path.lexists(target)
                and _parent_is_real(path, name)
            ):
                # Recreated since, but invisible to Git: do not overwrite.
                blocked.append(name)
            entry = before[name]
            data = await repo.git("cat-file", "blob", entry.blob, limit=MAX_BLOB)
            restored[name] = (entry.mode, data)
        if blocked:
            raise ChangesConflict(blocked)
        await asyncio.to_thread(_restore, path, removed, restored)
        return files
