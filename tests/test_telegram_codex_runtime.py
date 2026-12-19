import pytest

from agent_coder.telegram import codex_runtime as runtime


def test_extract_delta():
    event = {
        "method": "item/agentMessage/delta",
        "params": {"delta": "Hello"},
    }
    assert runtime.extract_delta(event) == "Hello"


def test_ignore_other_events():
    assert (
        runtime.extract_delta(
            {
                "method": "item/commandExecution/outputDelta",
                "params": {"delta": "internal output"},
            }
        )
        == ""
    )


def test_invalid_delta():
    assert (
        runtime.extract_delta(
            {
                "method": "item/agentMessage/delta",
                "params": {"delta": None},
            }
        )
        == ""
    )


def test_invalid_params():
    assert (
        runtime.extract_delta({"method": "item/agentMessage/delta", "params": []}) == ""
    )


def test_owner_isolation(monkeypatch):
    monkeypatch.setattr(runtime.config, "TELEGRAM_USER_ID", 100)
    identity = runtime.owner(100)

    assert identity.namespace == "telegram"
    assert identity.user_id == "100"
    assert identity.scope_id == "100"

    with pytest.raises(PermissionError):
        runtime.owner(200)


def test_disabled_runtime(monkeypatch):
    monkeypatch.delenv("TELEGRAM_CODEX_ENABLED", raising=False)
    assert not runtime.available()

    with pytest.raises(RuntimeError):
        runtime.manager()


@pytest.mark.asyncio
async def test_disabled_startup(monkeypatch):
    monkeypatch.delenv("TELEGRAM_CODEX_ENABLED", raising=False)
    await runtime.startup([])
    assert not runtime.available()
    await runtime.shutdown()


@pytest.fixture
def fake_manager(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    instance = AsyncMock()
    monkeypatch.setattr(runtime, "_manager", instance)
    monkeypatch.setattr(runtime.config, "TELEGRAM_USER_ID", 100)
    monkeypatch.setenv("TELEGRAM_CODEX_ENABLED", "1")
    monkeypatch.setattr(runtime.executor_state, "STATE_PATH", tmp_path / "state.json")
    runtime.executor_state.set_codex_session(100, "session-a")
    return instance


@pytest.mark.asyncio
async def test_execute_drains_and_cleans_up(fake_manager):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    async def events():
        yield {"method": "item/agentMessage/delta", "params": {"delta": "hello"}}
        yield {"method": "other", "params": {"delta": "hidden"}}

    handle = SimpleNamespace(
        id="task-a",
        events=events,
        wait=AsyncMock(
            return_value=SimpleNamespace(status=SimpleNamespace(value="completed"))
        ),
    )
    fake_manager.submit.return_value = handle
    assert await runtime.execute(100, "prompt", "123") == ("hello", "completed")
    fake_manager.submit.assert_awaited_once_with(
        runtime.owner(100), "session-a", "prompt", request_id="123"
    )
    assert not runtime.busy(100)
    assert not await runtime.cancel(100)


@pytest.mark.asyncio
async def test_cancel_during_admission(fake_manager):
    import asyncio
    from types import SimpleNamespace

    entered = asyncio.Event()
    release = asyncio.Event()

    async def submit(*args, **kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(id="task-a")

    fake_manager.submit.side_effect = submit
    task = asyncio.create_task(runtime.execute(100, "prompt", "123"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    fake_manager.cancel.assert_awaited_once_with(runtime.owner(100), "task-a")
    assert not runtime.busy(100)


@pytest.mark.asyncio
async def test_select_reuses_matching_workspace(fake_manager, tmp_path):
    from types import SimpleNamespace

    fake_manager.list_sessions.return_value = [
        SimpleNamespace(id="other", workspace=tmp_path / "other"),
        SimpleNamespace(id="matching", workspace=tmp_path),
    ]
    assert await runtime.select_session(100, tmp_path) == "matching"
    assert runtime.executor_state.get_codex_session(100) == "matching"
    fake_manager.create_session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_fails", [False, True])
async def test_execute_reasoning_callback(fake_manager, callback_fails):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    async def events():
        yield {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "reasoning",
                    "id": "reasoning-1",
                    "summary": ["Public summary"],
                    "content": ["Private reasoning"],
                }
            },
        }
        yield {
            "method": "item/reasoning/textDelta",
            "params": {"delta": "Private reasoning"},
        }
        yield {
            "method": "item/commandExecution/outputDelta",
            "params": {"delta": "Internal command"},
        }
        yield {
            "method": "item/agentMessage/delta",
            "params": {"delta": "Final answer"},
        }

    handle = SimpleNamespace(
        id="task-reasoning",
        events=events,
        wait=AsyncMock(
            return_value=SimpleNamespace(status=SimpleNamespace(value="completed"))
        ),
    )

    fake_manager.submit.return_value = handle
    callback = AsyncMock()

    if callback_fails:
        callback.side_effect = RuntimeError("Delivery failed")

    result = await runtime.execute(
        100,
        "prompt",
        "reasoning-test",
        on_reasoning=callback,
    )

    assert result == ("Final answer", "completed")
    callback.assert_awaited_once_with("Public summary")
    assert not runtime.busy(100)
