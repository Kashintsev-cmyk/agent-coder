import subprocess

import pytest

from agent_coder.core import changes as ch
from agent_coder.workspace_lock import acquire


def git(path, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=path, check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip


@pytest.fixture
async def repo(tmp_path):
    path = (tmp_path / "proj").resolve()
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / ".gitignore").write_text("data/\n*.log\n")
    (path / "a.py").write_text("one\n")
    (path / "b.py").write_text("bee\n")
    (path / "run.sh").write_text("#!/bin/sh\n")
    (path / "run.sh").chmod(0o755)
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    lease = await acquire(path)
    yield path, lease
    lease.release()


async def task(repo, edit):
    path, lease = repo
    base, _ = await ch.take_snapshot(path, lease, "t-base")
    edit(path)
    after, large = await ch.take_snapshot(path, lease, "t-after", base=base)
    return base, after, await ch.describe(path, lease, base, after, large)


def edit_all(path):
    (path / "a.py").write_text("two\n")
    (path / "b.py").unlink()
    (path / "run.sh").rename(path / "go.sh")
    (path / "new dir").mkdir()
    (path / "new dir" / "tokenizer й.py").write_text("x\n")


async def test_diff_excludes_earlier_edits_and_keeps_index(repo):
    path, _ = repo
    (path / "b.py").write_text("user edit\n")
    git(path, "add", "b.py")
    before = git(path, "status", "--porcelain")
    _, _, found = await task(repo, lambda p: (p / "a.py").write_text("two\n"))
    assert found.files == ["a.py"]
    assert "+two" in found.diff and "user edit" not in found.diff
    assert found.dirty_before == []
    assert " M a.py" in git(path, "status", "--porcelain")
    assert before.strip() in git(path, "status", "--porcelain")


async def test_rollback_restores_everything_including_earlier_edits(repo):
    path, lease = repo
    (path / "a.py").write_text("user edit\n")
    (path / "note.txt").write_text("untracked\n")
    before = git(path, "status", "--porcelain")

    def edit(p):
        edit_all(p)
        (p / "note.txt").unlink()

    base, after, found = await task(repo, edit)
    assert found.dirty_before == ["a.py", "note.txt"]
    assert found.files == [
        "a.py",
        "b.py",
        "go.sh",
        "new dir/tokenizer й.py",
        "note.txt",
        "run.sh",
    ]
    await ch.rollback(path, lease, base, after)
    assert (path / "a.py").read_text() == "user edit\n"
    assert (path / "note.txt").read_text() == "untracked\n"
    assert (path / "run.sh").stat().st_mode & 0o111
    assert not (path / "new dir").exists()
    assert git(path, "status", "--porcelain") == before


async def test_rollback_refuses_after_user_edit(repo):
    path, lease = repo
    base, after, _ = await task(repo, edit_all)
    (path / "a.py").write_text("mine\n")
    with pytest.raises(ch.ChangesConflict) as error:
        await ch.rollback(path, lease, base, after)
    assert error.value.files == ["a.py"]
    assert not (path / "b.py").exists()
    assert (path / "go.sh").exists()


async def test_gitignore_edit_does_not_endanger_local_data(repo):
    path, lease = repo
    (path / "data").mkdir()
    (path / "data" / "users.txt").write_text("precious")
    base, after, found = await task(repo, lambda p: (p / ".gitignore").write_text(""))
    assert found.files == [".gitignore"]
    await ch.rollback(path, lease, base, after)
    assert (path / "data" / "users.txt").read_text() == "precious"


async def test_gitignore_and_ignored_files_are_left_alone(repo):
    path, lease = repo
    (path / "old.log").write_text("local\n")

    def edit(p):
        (p / "a.py").write_text("two\n")
        (p / "new.log").write_text("from task\n")

    base, after, found = await task(repo, edit)
    assert found.files == ["a.py"]
    await ch.rollback(path, lease, base, after)
    assert (path / ".gitignore").read_text() == "data/\n*.log\n"
    assert (path / "old.log").read_text() == "local\n"
    assert (path / "new.log").read_text() == "from task\n"


async def test_newly_ignored_tracked_file_is_still_seen(repo):
    def edit(p):
        (p / ".gitignore").write_text("a.py\n")
        (p / "a.py").write_text("hidden\n")

    _, _, found = await task(repo, edit)
    assert found.files == [".gitignore", "a.py"]


async def test_secrets_and_large_files_are_not_stored(repo, monkeypatch):
    path, _ = repo
    monkeypatch.setattr(ch, "MAX_NEW_FILE", 100)
    (path / "mine.bin").write_bytes(b"0" * 200)

    def edit(p):
        (p / ".env").write_text("KEY=1")
        (p / "big.bin").write_bytes(b"0" * 200)
        (p / "a.py").write_text("two\n")

    _, _, found = await task(repo, edit)
    assert found.files == ["a.py"]
    assert found.skipped == ["big.bin"]


async def test_commit_takes_only_task_files(repo):
    path, lease = repo
    (path / "other.txt").write_text("staged by user\n")
    git(path, "add", "other.txt")
    base, after, _ = await task(repo, edit_all)
    created = await ch.commit(path, lease, base, after, "Задача\n\nдетали")
    assert git(path, "rev-parse", "HEAD").strip() == created
    assert git(path, "status", "--porcelain") == "A  other.txt\n"
    assert git(path, "log", "-1", "--format=%s").strip() == "Задача"
    with pytest.raises(ValueError, match="уже в коммите"):
        await ch.commit(path, lease, base, after, "again")


async def test_commit_normalizes_line_endings_but_rollback_keeps_them(repo):
    path, lease = repo
    (path / ".gitattributes").write_text("*.txt text\n")
    (path / "w.txt").write_bytes(b"a\r\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "crlf")
    base, after, _ = await task(repo, lambda p: (p / "w.txt").write_bytes(b"b\r\n"))
    await ch.commit(path, lease, base, after, "w")
    assert git(path, "show", "HEAD:w.txt") == "b\n"
    await ch.rollback(path, lease, base, after)
    assert (path / "w.txt").read_bytes() == b"a\r\n"


async def test_file_directory_and_symlink_swaps(repo):
    path, lease = repo
    (path / "pkg").mkdir()
    (path / "pkg" / "m.py").write_text("m\n")

    def edit(p):
        (p / "a.py").unlink()
        (p / "a.py").mkdir()
        (p / "a.py" / "inner").write_text("i")
        (p / "pkg" / "m.py").unlink()
        (p / "pkg").rmdir()
        (p / "pkg").symlink_to("/tmp")

    base, after, _ = await task(repo, edit)
    await ch.rollback(path, lease, base, after)
    assert (path / "a.py").read_text() == "one\n"
    assert not (path / "pkg").is_symlink()
    assert (path / "pkg" / "m.py").read_text() == "m\n"


async def test_ignored_data_in_new_directory_blocks_rollback(repo):
    path, lease = repo

    def edit(p):
        (p / "a.py").unlink()
        (p / "a.py").mkdir()
        (p / "a.py" / "x.log").write_text("log")

    base, after, _ = await task(repo, edit)
    with pytest.raises(ch.ChangesConflict):
        await ch.rollback(path, lease, base, after)
    assert (path / "a.py" / "x.log").exists()


async def test_snapshot_survives_restart(repo):
    path, lease = repo
    base, after, _ = await task(repo, edit_all)
    assert await ch.load_snapshot(path, lease, base.commit) == base
    assert await ch.load_snapshot(path, lease, after.commit) == after


async def test_repository_without_commits(tmp_path):
    path = (tmp_path / "empty").resolve()
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    lease = await acquire(path)
    try:
        base, after, found = await task(
            (path, lease), lambda p: (p / "a.py").write_text("x\n")
        )
        assert found.files == ["a.py"]
        await ch.commit(path, lease, base, after, "first")
        assert git(path, "status", "--porcelain") == ""
    finally:
        lease.release()


async def test_rollback_in_repository_without_commits(tmp_path):
    path = (tmp_path / "empty").resolve()
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "mine.py").write_text("mine\n")
    lease = await acquire(path)
    try:
        base, after, found = await task(
            (path, lease), lambda p: (p / "a.py").write_text("x\n")
        )
        assert found.files == ["a.py"]
        await ch.rollback(path, lease, base, after)
        assert not (path / "a.py").exists()
        assert (path / "mine.py").read_text() == "mine\n"
    finally:
        lease.release()
