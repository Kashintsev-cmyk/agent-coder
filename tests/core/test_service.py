import asyncio
import subprocess
from pathlib import Path

import pytest

from agent_coder.core.service import TaskService


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("1\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "init")
    return root.resolve()


class Fake:
    name = "fake"


def fake_runner(edits, error=None):
    calls = []

    async def runner(adapter, request, lease, emit, timeout_s):
        calls.append(request)
        index = len(calls) - 1
        if index < len(edits) and edits[index]:
            name, text = edits[index]
            (request.workspace / name).write_text(text)
        return "s1", "готово", error

    return runner, calls


def fake_checks(*results):
    queue = list(results)

    async def checks(workspace, lease):
        return queue.pop(0)

    return checks


def fake_push(fail=None):
    calls = []

    async def push(workspace, lease):
        calls.append(workspace)
        if fail:
            raise RuntimeError(fail)
        return "pushed"

    return push, calls


def send(repo, runner, checks, message="добавь b", push=None):
    push = push or fake_push()[0]
    service = TaskService({"fake": Fake()}, runner=runner, checks=checks, push=push)
    return asyncio.run(service.send(repo, "fake", message))


def test_reply_without_changes_does_nothing(repo):
    runner, calls = fake_runner([None])
    out = send(repo, runner, fake_checks())
    assert out.files == [] and out.commit is None and len(calls) == 1
    assert git(repo, "rev-list", "--count", "HEAD") == "1"


def test_green_checks_commit_task_files(repo):
    runner, _ = fake_runner([("b.txt", "2\n")])
    out = send(repo, runner, fake_checks(("passed", "ok")))
    assert out.files == ["b.txt"] and out.checks == "passed" and out.commit
    assert git(repo, "log", "-1", "--format=%s") == "agent(fake): добавь b"
    assert git(repo, "show", "HEAD:b.txt") == "2"


def test_not_run_checks_still_commit(repo):
    runner, _ = fake_runner([("b.txt", "2\n")])
    out = send(repo, runner, fake_checks(("not_run", "нет .venv")))
    assert out.commit and out.checks == "not_run"


def test_failed_checks_are_fixed_in_same_session(repo):
    runner, calls = fake_runner([("b.txt", "bad\n"), ("b.txt", "good\n")])
    out = send(repo, runner, fake_checks(("failed", "E boom"), ("passed", "ok")))
    assert len(calls) == 2 and out.commit
    assert calls[1].resume_id == "s1" and "E boom" in calls[1].prompt
    assert git(repo, "show", "HEAD:b.txt") == "good"


def test_still_failing_after_attempts_is_not_committed(repo):
    runner, calls = fake_runner([("b.txt", "1\n"), ("b.txt", "2\n"), ("b.txt", "3\n")])
    out = send(repo, runner, fake_checks(*[("failed", "E")] * 3))
    assert len(calls) == 3 and out.commit is None and out.checks == "failed"
    assert git(repo, "rev-list", "--count", "HEAD") == "1"


def test_agent_error_is_not_committed(repo):
    runner, _ = fake_runner([("b.txt", "2\n")], error="Not logged in")
    out = send(repo, runner, fake_checks())
    assert out.error == "Not logged in" and out.commit is None
    assert out.files == ["b.txt"]


def test_commit_is_pushed(repo):
    runner, _ = fake_runner([("b.txt", "2\n")])
    push, calls = fake_push()
    out = send(repo, runner, fake_checks(("passed", "ok")), push=push)
    assert out.commit and out.push == "pushed" and len(calls) == 1


def test_failed_push_keeps_commit(repo):
    runner, _ = fake_runner([("b.txt", "2\n")])
    push, _ = fake_push(fail="no network")
    out = send(repo, runner, fake_checks(("passed", "ok")), push=push)
    assert out.commit and out.push is None and out.push_error == "no network"
    assert git(repo, "rev-list", "--count", "HEAD") == "2"


def test_no_commit_means_no_push(repo):
    runner, _ = fake_runner([None])
    push, calls = fake_push()
    out = send(repo, runner, fake_checks(), push=push)
    assert out.commit is None and calls == []
