import asyncio
import os
import sys
from pathlib import Path

import pytest

from agent_coder.codex import CodexClient, CodexSessionManager
from agent_coder.codex.errors import Conflict, NotFound
from agent_coder.codex.models import (
    ErrorCode,
    OwnerRef,
)
from agent_coder.codex.models import (
    SessionStatus as S,
)
from agent_coder.codex.models import (
    TaskStatus as T,
)
from agent_coder.codex.store import SessionStore
from agent_coder.workspace_lock import WorkspaceBusy, acquire, hold

pytestmark = pytest.mark.asyncio
OWNER = OwnerRef("cli", "one", "local")
OTHER = OwnerRef("cli", "two", "local")


@pytest.fixture
def binary(tmp_path):
    target = tmp_path / "mock"
    target.write_bytes(
        Path(__file__)
        .with_name("fixtures")
        .joinpath("codex/fake_app_server.py")
        .read_bytes()
    )
    target.chmod(0o700)
    return target


def project(tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    (root / ".git").mkdir()
    return root


async def delta(handle):
    async with asyncio.timeout(6):
        async for event in handle.events():
            if event["method"] == "item/agentMessage/delta":
                return event["params"]["delta"]
    pytest.fail("No delta")


async def test_hooks_before_turn(binary, tmp_path):
    seen = []

    async def process(pid):
        os.kill(pid, 0)
        seen.append("start")

    async def thread(tid):
        seen.append(tid)
        raise ValueError("store fault")

    async with CodexClient(
        tmp_path, binary, on_process_started=process, on_thread_ready=thread
    ) as client:
        with pytest.raises(ValueError, match="store fault"):
            async for _ in client.stream("hello"):
                pytest.fail()
        assert client.turn_id is None and client._seq == 3
    assert seen == ["start", "t"]
    (await acquire(tmp_path)).release()


async def test_parallel_cancel_shutdown(tmp_path, binary):
    first, second, third = [project(tmp_path, n) for n in ("wait", "wait2", "third")]
    db = tmp_path / "db"
    async with CodexSessionManager(db, binary, [first, second, third]) as manager:
        with pytest.raises(Conflict, match="lock"):
            async with CodexSessionManager(db, binary, [first]):
                pytest.fail()
        a, b, c = [
            await manager.create_session(OWNER, p) for p in (first, second, third)
        ]
        alias = await manager.create_session(OTHER, first)
        one, duplicate = await asyncio.gather(
            *(manager.submit(OWNER, a.id, "hello", request_id="1") for _ in range(2))
        )
        assert one is duplicate
        with pytest.raises(WorkspaceBusy):
            await manager.submit(OTHER, alias.id, "hello", request_id="1")
        two = await manager.submit(OWNER, b.id, "hello", request_id="1")
        assert await asyncio.gather(delta(one), delta(two)) == ["hi", "hi"]
        with pytest.raises(Conflict, match="limit"):
            await manager.submit(OWNER, c.id, "hello", request_id="1")
        assert (await manager.get_session(OWNER, c.id)).last_task_id is None
        with pytest.raises(NotFound):
            await manager.cancel(OTHER, one.id)
        waiting = asyncio.create_task(one.wait())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert (await manager.get_task(OWNER, one.id)).status == T.RUNNING
        results = await asyncio.gather(
            manager.cancel(OWNER, one.id), manager.cancel(OWNER, one.id)
        )
        assert results[0] == results[1] and results[0].status == T.INTERRUPTED
        assert (await manager.get_task(OWNER, two.id)).status == T.RUNNING
        await asyncio.gather(manager.shutdown(), manager.shutdown())
        assert (await two.wait()).status == T.INTERRUPTED
        with pytest.raises(Conflict):
            await manager.submit(OWNER, a.id, "hello", request_id="2")
    for path in (first, second):
        (await acquire(path)).release()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("ok", T.COMPLETED),
        ("failed", T.FAILED),
        ("eof", T.UNKNOWN),
        ("unsafe", T.UNKNOWN),
        ("key", T.UNKNOWN),
    ],
)
async def test_result_replay_and_review(tmp_path, binary, mode, expected):
    root = project(tmp_path, mode)
    db = tmp_path / "db"
    async with CodexSessionManager(db, binary, [root]) as manager:
        s = await manager.create_session(OWNER, root)
        handle = await manager.submit(OWNER, s.id, "hello", request_id="r")
        result = await handle.wait()
        assert result.status == expected
        if mode in ("ok", "failed", "eof"):
            assert result.turn_id == "u" and result.thread_id == "t"
        events = [event async for event in handle.events()]
        if mode in ("ok", "failed"):
            assert events[-1]["method"] == "turn/completed"
        with pytest.raises(Conflict):
            await anext(handle.events())
    async with CodexSessionManager(db, binary, [root]) as manager:
        replay = await manager.submit(OWNER, s.id, "never sent", request_id="r")
        assert await replay.wait() == result
        assert [event async for event in replay.events()] == []
        saved = await manager.get_session(OWNER, s.id)
        if expected == T.UNKNOWN:
            assert saved.status == S.NEEDS_REVIEW
            other = await manager.create_session(OTHER, root)
            with pytest.raises(Conflict, match="review"):
                await manager.submit(OTHER, other.id, "hello", request_id="z")
            assert (
                await manager.acknowledge_review(OWNER, s.id, revision=saved.revision)
            ).status == S.READY
        else:
            assert saved.status == S.READY


async def test_default_only_and_paths(tmp_path, binary):
    db = tmp_path / "db"
    root = project(tmp_path, "project")
    async with SessionStore(db / "state.sqlite3") as store:
        foreign = await store.create_session(
            OWNER, root, workspace_key="ignored", profile_id="work"
        )
        t = await store.create_task(OWNER, foreign.id, request_id="f")
    async with CodexSessionManager(db, binary, [root]) as manager:
        assert await manager.list_sessions(OWNER) == []
        with pytest.raises(Conflict, match="profile"):
            await manager.submit(OWNER, foreign.id, "hello", request_id="r")
        with pytest.raises(Conflict):
            await manager.create_session(OWNER, tmp_path)
        s = await manager.create_session(OWNER, root)
        with pytest.raises(ValueError):
            await manager.submit(OWNER, s.id, " ", request_id="empty")
        async with hold(root):
            with pytest.raises(WorkspaceBusy):
                await manager.submit(OWNER, s.id, "hello", request_id="busy")
        root.rename(tmp_path / "moved")
        root.mkdir()
        with pytest.raises(Conflict, match="changed"):
            await manager.submit(OWNER, s.id, "hello", request_id="z")
    async with SessionStore(db / "state.sqlite3") as store:
        assert await store.get_task(OWNER, t.id) == t


async def test_recover_abandoned_tasks_without_replay(tmp_path, binary):
    db = tmp_path / "db"
    root = project(tmp_path, "ok")
    async with SessionStore(db / "state.sqlite3") as store:
        tasks = []
        for index, state in enumerate(
            (T.QUEUED, T.STARTING, T.RUNNING, T.CANCELLING, T.FINALIZING)
        ):
            s = await store.create_session(OWNER, root, workspace_key="project")
            task = await store.create_task(OWNER, s.id, request_id="r")
            if state != T.QUEUED:
                task = await store.transition_task(
                    OWNER, task.id, T.STARTING, revision=task.revision
                )
            if state not in (T.QUEUED, T.STARTING):
                task = await store.bind_thread(
                    OWNER, task.id, f"thread-{index}", revision=task.revision
                )
                task = await store.transition_task(
                    OWNER,
                    task.id,
                    T.RUNNING,
                    revision=task.revision,
                    turn_id=f"turn-{index}",
                )
            if state in (T.CANCELLING, T.FINALIZING):
                task = await store.transition_task(
                    OWNER, task.id, state, revision=task.revision
                )
            tasks.append(task)
    async with CodexSessionManager(db, binary, [root]) as manager:
        for original in tasks:
            recovered = await manager.get_task(OWNER, original.id)
            assert recovered.status == (
                T.CANCELLED if original.status == T.QUEUED else T.UNKNOWN
            )
            assert recovered.error_code == ErrorCode.MANAGER_RESTART
            assert recovered.turn_id == original.turn_id
            assert (await manager.get_session(OWNER, original.session_id)).status == (
                S.READY if original.status == T.QUEUED else S.NEEDS_REVIEW
            )
        assert not manager._workers


async def test_real_manager_crash_with_mock_server(tmp_path, binary):
    root = project(tmp_path, "wait")
    db = tmp_path / "db"
    script = """
import asyncio, os, sys
from pathlib import Path
from agent_coder.codex import CodexSessionManager
from agent_coder.codex.models import OwnerRef
async def run():
    owner=OwnerRef("cli","one","local")
    db,binary,root=map(Path,sys.argv[1:])
    async with CodexSessionManager(db,binary,[root]) as m:
        session=await m.create_session(owner,root)
        task=await m.submit(owner,session.id,"hello",request_id="r")
        async for e in task.events():
            if e["method"]=="item/agentMessage/delta":
                os._exit(47)
asyncio.run(run())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(db), str(binary), str(root)
    )
    try:
        assert await asyncio.wait_for(proc.wait(), 10) == 47
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    async with CodexSessionManager(db, binary, [root]) as manager:
        (s,) = await manager.list_sessions(OWNER)
        assert s.status == S.NEEDS_REVIEW and s.thread_id == "t"
        assert s.last_task_id
        task = await manager.get_task(OWNER, s.last_task_id)
        assert task.turn_id == "u" and task.status == T.UNKNOWN
        assert not manager._workers
    (await acquire(root, timeout=3)).release()


async def test_task_timeout_releases_workspace(tmp_path, binary):
    root = project(tmp_path, "wait")
    async with CodexSessionManager(
        tmp_path / "db", binary, [root], task_timeout=1.5
    ) as manager:
        session = await manager.create_session(OWNER, root)
        handle = await manager.submit(OWNER, session.id, "hello", request_id="t")
        assert await delta(handle) == "hi"
        task = await asyncio.wait_for(handle.wait(), 6)
        assert task.status == T.INTERRUPTED and task.error_code == ErrorCode.TIMEOUT
        (await acquire(root)).release()


async def test_failed_commit_blocks_workspace(tmp_path, binary, monkeypatch):
    root = project(tmp_path, "ok")

    async def fail(*args, **kwargs):
        raise Conflict("store failed")

    async with CodexSessionManager(tmp_path / "db", binary, [root]) as manager:
        session = await manager.create_session(OWNER, root)
        monkeypatch.setattr(manager._store, "transition_task", fail)
        handle = await manager.submit(OWNER, session.id, "hello", request_id="fault")
        with pytest.raises(Conflict, match="store failed"):
            await handle.wait()
        another = await manager.create_session(OWNER, root)
        with pytest.raises(Conflict, match="review"):
            await manager.submit(OWNER, another.id, "hello", request_id="next")


async def test_allowed_subdirectory_does_not_expand_to_worktree(tmp_path, binary):
    repo = project(tmp_path, "repo")
    allowed = repo / "allowed"
    sibling = repo / "sibling"
    allowed.mkdir()
    sibling.mkdir()
    async with CodexSessionManager(tmp_path / "db", binary, [allowed]) as manager:
        await manager.create_session(OWNER, allowed)
        for directory in (repo, sibling):
            with pytest.raises(Conflict, match="not allowed"):
                await manager.create_session(OWNER, directory)


@pytest.mark.parametrize(
    ("action", "remaining", "approved", "allowed"),
    [
        ("allow", 80, False, True),
        ("warn", 20, False, True),
        ("warn", None, False, True),
        ("confirm", 10, True, True),
        ("confirm", 10, False, False),
        ("block", 0, True, False),
    ],
)
async def test_quota_admission_policy(
    tmp_path,
    binary,
    monkeypatch,
    action,
    remaining,
    approved,
    allowed,
):
    from agent_coder.codex.limits import QuotaAction, QuotaDecision
    from agent_coder.codex.manager import QuotaAdmissionError

    root = project(tmp_path, "ok")
    approvals = []
    warnings = []

    async def approve(*args):
        approvals.append(args)
        return approved

    async def quota():
        return QuotaDecision(QuotaAction(action), remaining, "test")

    async with CodexSessionManager(
        tmp_path / "db", binary, [root], approve=approve
    ) as manager:
        monkeypatch.setattr(manager, "_quota_decision_locked", quota)
        session = await manager.create_session(OWNER, root)

        async def submit():
            return await manager.submit(
                OWNER,
                session.id,
                "hello",
                request_id="quota-test",
                on_quota=warnings.append,
            )

        if allowed:
            handle = await submit()
            assert (await handle.wait()).status == T.COMPLETED
        else:
            with pytest.raises(QuotaAdmissionError):
                await submit()
            saved = await manager.get_session(OWNER, session.id)
            assert saved.last_task_id is None

        assert len(approvals) == int(action == "confirm")
        assert len(warnings) == int(action == "warn")


async def test_quota_cancel_pending_confirmation(
    tmp_path,
    binary,
    monkeypatch,
):
    from agent_coder.codex.limits import QuotaAction, QuotaDecision

    root = project(tmp_path, "ok")
    entered = asyncio.Event()
    closed = asyncio.Event()
    cancel = asyncio.Event()

    async def approve(*args):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()

    async def quota():
        return QuotaDecision(QuotaAction.CONFIRM, 10, "quota_critical")

    async with CodexSessionManager(
        tmp_path / "db", binary, [root], approve=approve
    ) as manager:
        monkeypatch.setattr(manager, "_quota_decision_locked", quota)
        session = await manager.create_session(OWNER, root)

        task = asyncio.create_task(
            manager.submit(
                OWNER,
                session.id,
                "hello",
                request_id="quota-cancel",
                admission_cancel=cancel,
            )
        )

        async with asyncio.timeout(3):
            await entered.wait()
            cancel.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert closed.is_set()
        assert not manager._gate.locked()
        saved = await manager.get_session(OWNER, session.id)
        assert saved.last_task_id is None


async def test_quota_exhausted_after_confirmation(
    tmp_path,
    binary,
    monkeypatch,
):
    from agent_coder.codex.limits import QuotaAction, QuotaDecision
    from agent_coder.codex.manager import QuotaAdmissionError

    root = project(tmp_path, "ok")
    decisions = iter(
        [
            QuotaDecision(QuotaAction.CONFIRM, 10, "quota_critical"),
            QuotaDecision(QuotaAction.BLOCK, 0, "quota_exhausted"),
        ]
    )

    async def approve(*args):
        return True

    async def quota():
        return next(decisions)

    async with CodexSessionManager(
        tmp_path / "db", binary, [root], approve=approve
    ) as manager:
        monkeypatch.setattr(manager, "_quota_decision_locked", quota)
        session = await manager.create_session(OWNER, root)

        with pytest.raises(QuotaAdmissionError) as exc:
            await manager.submit(
                OWNER,
                session.id,
                "hello",
                request_id="quota-recheck",
            )

        assert exc.value.decision.action == QuotaAction.BLOCK
        saved = await manager.get_session(OWNER, session.id)
        assert saved.last_task_id is None


async def test_quota_approval_accepts_future(tmp_path, binary, monkeypatch):
    from agent_coder.codex.limits import QuotaAction, QuotaDecision

    root = project(tmp_path, "ok")

    def approve(*args):
        future = asyncio.get_running_loop().create_future()
        future.set_result(True)
        return future

    async def quota():
        return QuotaDecision(QuotaAction.CONFIRM, 10, "test")

    async with CodexSessionManager(
        tmp_path / "db", binary, [root], approve=approve
    ) as manager:
        monkeypatch.setattr(manager, "_quota_decision_locked", quota)
        session = await manager.create_session(OWNER, root)
        handle = await manager.submit(
            OWNER, session.id, "hello", request_id="quota-future"
        )
        assert (await handle.wait()).status == T.COMPLETED
