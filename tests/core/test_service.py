import asyncio
import os
import subprocess
import sys
import time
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
    assert git(repo, "log", "-1", "--format=%s") == "agent(fake): b.txt"
    body = git(repo, "log", "-1", "--format=%b")
    assert "Запрос:\nдобавь b" in body and "Итог агента:\nготово" in body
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


def test_stop_kills_run_and_keeps_edits_uncommitted(repo):
    stop = asyncio.Event()
    started = asyncio.Event()
    cancelled = []

    async def runner(adapter, request, lease, emit, timeout_s):
        (request.workspace / "b.txt").write_text("2\n")
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "s2", "never", None

    async def main():
        service = TaskService(
            {"fake": Fake()}, runner=runner, checks=fake_checks(), push=fake_push()[0]
        )
        task = asyncio.create_task(
            service.send(repo, "fake", "долгая задача", resume_id="s1", stop=stop)
        )
        await asyncio.wait_for(started.wait(), 5)
        stop.set()
        return await asyncio.wait_for(task, 5)

    out = asyncio.run(main())
    assert cancelled == [True]
    assert out.cancelled and out.error and out.commit is None
    assert out.session_id == "s1" and out.files == ["b.txt"]
    assert (repo / "b.txt").read_text() == "2\n"
    assert git(repo, "rev-list", "--count", "HEAD") == "1"


def test_stop_during_checks_skips_commit_and_fixes(repo):
    stop = asyncio.Event()
    runner, calls = fake_runner([("b.txt", "2\n")])

    async def checks(workspace, lease):
        stop.set()
        return "failed", "boom"

    async def main():
        service = TaskService(
            {"fake": Fake()}, runner=runner, checks=checks, push=fake_push()[0]
        )
        return await service.send(repo, "fake", "задача", stop=stop)

    out = asyncio.run(main())
    assert out.cancelled and out.commit is None and len(calls) == 1
    assert git(repo, "rev-list", "--count", "HEAD") == "1"


def test_unset_stop_changes_nothing(repo):
    runner, _ = fake_runner([("b.txt", "2\n")])

    async def main():
        service = TaskService(
            {"fake": Fake()},
            runner=runner,
            checks=fake_checks(("passed", "ok")),
            push=fake_push()[0],
        )
        return await service.send(repo, "fake", "добавь b", stop=asyncio.Event())

    out = asyncio.run(main())
    assert not out.cancelled and out.commit


def test_stopped_run_kills_agent_process(repo, tmp_path, monkeypatch):
    """The real runner: cancelling the run kills the agent's process group."""
    from agent_coder.core import service as module
    from agent_coder.core.adapters.base import Command

    pidfile = tmp_path / "child.pid"
    script = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )

    class Sleeper:
        name = "sleeper"

        def command(self, request):
            return Command(
                [sys.executable, "-c", script], "", dict(os.environ), tmp_path
            )

        def parse(self, line):
            return []

    monkeypatch.setattr(module, "sandbox_argv", lambda workspace, state, argv: argv)
    stop = asyncio.Event()

    async def main():
        service = TaskService({"sleeper": Sleeper()}, checks=fake_checks())
        task = asyncio.create_task(service.send(repo, "sleeper", "спи", stop=stop))
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text():
                break
            await asyncio.sleep(0.05)
        stop.set()
        return await asyncio.wait_for(task, 10)

    out = asyncio.run(main())
    assert out.cancelled
    child = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("agent child process survived the stop")


def test_commit_subject_lists_files_not_the_chat_remark():
    from agent_coder.core.service import _commit_message

    text = _commit_message(
        "codex", "Да, хорошо, давай так", ["a/x.py", "b/y.py", "c.md", "d.txt"], "ok"
    )
    assert text.splitlines()[0] == "agent(codex): x.py, y.py, c.md и ещё 1"
    long = _commit_message("claude", "з" * 5000, ["a.py"], "о" * 5000)
    assert len(long) < 2000 and long.splitlines()[0] == "agent(claude): a.py"
