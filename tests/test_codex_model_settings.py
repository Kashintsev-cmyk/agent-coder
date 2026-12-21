"""Isolated regression tests for Codex model selection and task snapshots."""

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent_coder.codex.client import CodexClient
from agent_coder.codex.errors import Conflict, NotFound
from agent_coder.codex.manager import CodexSessionManager
from agent_coder.codex.model_settings import (
    Catalog,
    ModelChoice,
    ModelSettings,
    fallback_catalog,
    parse_choices,
)
from agent_coder.codex.models import OwnerRef, TaskStatus
from agent_coder.codex.protocol import policy, sandbox_policy
from agent_coder.codex.store import _MIGRATIONS, SessionStore
from agent_coder.codex.transport import CodexError
from agent_coder.image_attachment import ImageAttachment

OWNER = OwnerRef("test", "owner", "chat")
OTHER = OwnerRef("test", "other", "chat")
CATALOG = Catalog(
    (
        ModelChoice("model-a", ("low", "high"), "low"),
        ModelChoice("model-b", ("medium",), "medium"),
    ),
    True,
)


def item(model="model-a", *, hidden=False):
    return {
        "id": "catalog-id",
        "model": model,
        "hidden": hidden,
        "defaultReasoningEffort": "low",
        "supportedReasoningEfforts": [
            {"reasoningEffort": "low"},
            {"reasoningEffort": "high"},
            {"reasoningEffort": "bad value"},
        ],
    }


class ModelSettingsTests(unittest.TestCase):
    def test_catalog_uses_model_value_and_advertised_effort(self):
        choices = parse_choices([item(), item("hidden", hidden=True)])
        self.assertEqual(choices, (ModelChoice("model-a", ("low", "high"), "low"),))
        self.assertRaises(
            ValueError, CATALOG.validate, ModelSettings("model-a", "medium")
        )
        self.assertRaises(ValueError, ModelSettings, None, "high")
        self.assertRaises(ValueError, ModelSettings, "bad\nmodel")

    def test_fallback_does_not_invent_efforts(self):
        fallback = fallback_catalog("model-a,bad;arg,model-a,model-b")
        self.assertEqual(
            [choice.model for choice in fallback.choices], ["model-a", "model-b"]
        )
        fallback.validate(ModelSettings("model-a"))
        self.assertRaises(
            ValueError, fallback.validate, ModelSettings("model-a", "high")
        )


class AsyncModelSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    async def test_migration_from_v4_and_owner_scoped_settings(self):
        path = self.root / "old.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            for migration in _MIGRATIONS[:-1]:
                for statement in migration:
                    db.execute(statement)
            db.execute("PRAGMA user_version=4")
            db.execute(
                """INSERT INTO codex_sessions
                (id,namespace,user_id,scope_id,workspace,workspace_key,profile_id,
                status,created_at,updated_at,write_enabled)
                VALUES ('old','test','owner','chat',?,'key','default','ready',
                '2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',1)""",
                (str(self.root),),
            )
        async with SessionStore(path) as store:
            old = await store.get_session(OWNER, "old")
            self.assertIsNone(old.model_settings)
            self.assertTrue(old.write_enabled)
            await store.set_model_defaults(
                OWNER, "default", ModelSettings("model-a", "low")
            )
            self.assertIsNone(await store.model_defaults(OTHER, "default"))
            self.assertIsNone(await store.model_defaults(OWNER, "another"))
            with self.assertRaises(NotFound):
                await store.set_model_settings(
                    OTHER, old.id, ModelSettings(), revision=old.revision
                )
            saved = await store.set_model_settings(
                OWNER,
                old.id,
                ModelSettings("model-b", "medium"),
                revision=old.revision,
            )
            with self.assertRaises(Conflict):
                await store.set_model_settings(
                    OWNER, old.id, None, revision=old.revision
                )
            self.assertTrue(saved.write_enabled)
        async with SessionStore(path) as store:
            saved = await store.get_session(OWNER, "old")
            self.assertEqual(saved.model_settings, ModelSettings("model-b", "medium"))
            self.assertEqual(
                await store.model_defaults(OWNER, "default"),
                ModelSettings("model-a", "low"),
            )
            await store.set_model_settings(
                OWNER, saved.id, None, revision=saved.revision
            )
            self.assertIsNone((await store.get_session(OWNER, "old")).model_settings)

    async def test_one_time_settings_consume_only_at_task_creation(self):
        async with SessionStore(self.root / "store.sqlite3") as store:
            session = await store.create_session(OWNER, self.root, workspace_key="key")
            settings = ModelSettings("model-a", "high")
            session = await store.set_next_model_settings(
                OWNER,
                session.id,
                settings,
                revision=session.revision,
            )
            with self.assertRaises(Conflict):
                await store.create_task(
                    OWNER, session.id, request_id="request", settings=ModelSettings()
                )
            task = await store.create_task(
                OWNER, session.id, request_id="request", settings=settings
            )
            self.assertEqual(task.model_settings, settings)
            self.assertIsNone(
                (await store.get_session(OWNER, session.id)).next_model_settings
            )
            duplicate = await store.create_task(
                OWNER,
                session.id,
                request_id="request",
                settings=ModelSettings("model-b", "medium"),
            )
            self.assertEqual(duplicate, task)
            fresh = await store.get_session(OWNER, session.id)
            with self.assertRaises(Conflict):
                await store.set_model_settings(
                    OWNER, session.id, None, revision=fresh.revision
                )

    async def test_pagination_and_invalid_cursor(self):
        client = CodexClient(self.root, Path(sys.executable))
        with patch.object(
            client,
            "_call",
            AsyncMock(
                side_effect=[
                    {"data": [item()], "nextCursor": "second"},
                    {
                        "data": [item("model-b"), item("hidden", hidden=True)],
                        "nextCursor": None,
                    },
                ]
            ),
        ) as rpc:
            result = await client.list_models()
            self.assertEqual(
                [choice.model for choice in result.choices], ["model-a", "model-b"]
            )
            self.assertEqual(
                rpc.await_args_list[1].args,
                (
                    "model/list",
                    {"limit": 50, "includeHidden": False, "cursor": "second"},
                ),
            )
        with (
            patch.object(
                client,
                "_call",
                AsyncMock(return_value={"data": [], "nextCursor": "loop"}),
            ),
            self.assertRaises(CodexError),
        ):
            await client.list_models()

    async def test_thread_and_turn_payload_with_resume(self):
        for resume in (None, "thread"):
            client = CodexClient(
                self.root,
                Path(sys.executable),
                model="model-a",
                reasoning_effort="high",
            )
            # Mark the client open without a subprocess; exercise real stream construction.
            client._reader = asyncio.create_task(asyncio.sleep(0))
            response = {
                **policy(self.root),
                "modelProvider": "openai",
                "sandbox": sandbox_policy(False),
                "model": "model-a",
                "reasoningEffort": "high",
                "thread": {"id": "thread"},
            }
            await client._events.put(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread",
                        "turn": {"id": "turn", "status": "completed"},
                    },
                }
            )
            with patch.object(
                client,
                "_call",
                AsyncMock(side_effect=[response, {"turn": {"id": "turn"}}]),
            ) as rpc:
                image = (
                    ImageAttachment("data:image/jpeg;base64,/9j//9k=")
                    if resume
                    else None
                )
                events = [
                    event
                    async for event in client.stream("test", resume=resume, image=image)
                ]
                self.assertEqual(len(events), 1)
                method, thread = rpc.await_args_list[0].args
                self.assertEqual(method, "thread/resume" if resume else "thread/start")
                self.assertEqual(thread["config"], {"model_reasoning_effort": "high"})
                self.assertEqual(thread["sandbox"], "read-only")
                _, turn = rpc.await_args_list[1].args
                inputs = [{"type": "text", "text": "test"}]
                if image:
                    inputs.append({"type": "image", "url": image.url})
                self.assertEqual(turn["input"], inputs)
                self.assertEqual(turn["model"], "model-a")
                self.assertEqual(turn["effort"], "high")
                self.assertEqual(turn["sandboxPolicy"], sandbox_policy(False))
                self.assertEqual(client.reported_effort, "high")
            await client._reader

    async def test_default_does_not_invent_model_or_effort(self):
        client = CodexClient(self.root, Path(sys.executable))
        client._reader = asyncio.create_task(asyncio.sleep(0))
        response = {
            **policy(self.root),
            "modelProvider": "openai",
            "sandbox": sandbox_policy(False),
            "model": "model-b",
            "thread": {"id": "thread"},
        }
        await client._events.put(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread",
                    "turn": {"id": "turn", "status": "completed"},
                },
            }
        )
        with patch.object(
            client, "_call", AsyncMock(side_effect=[response, {"turn": {"id": "turn"}}])
        ) as rpc:
            _ = [event async for event in client.stream("test")]
            for call in rpc.await_args_list:
                self.assertNotIn("model", call.args[1])
                self.assertNotIn("effort", call.args[1])
                self.assertNotIn("config", call.args[1])
            self.assertEqual(client.reported_model, "model-b")
        await client._reader

    async def test_manager_rejects_stale_settings(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        low = ModelSettings("model-a", "low")
        high = ModelSettings("model-a", "high")

        async with CodexSessionManager(
            self.root / "state", Path(sys.executable), [workspace]
        ) as manager:
            with patch.object(
                manager, "_models_locked", AsyncMock(return_value=CATALOG)
            ) as catalog:
                await manager.set_model_settings(OWNER, low, profile="default")
                session = await manager.create_session(OWNER, workspace)

                await manager.set_model_settings(
                    OWNER,
                    high,
                    profile="default",
                    session_id=session.id,
                    expected_revision=session.revision,
                    expected_settings=low,
                )

                current = await manager.get_session(OWNER, session.id)
                self.assertEqual(current.model_settings, high)

                catalog.reset_mock()
                with self.assertRaises(Conflict):
                    await manager.set_model_settings(
                        OWNER,
                        low,
                        profile="default",
                        session_id=session.id,
                        expected_revision=session.revision,
                        expected_settings=low,
                    )
                catalog.assert_not_awaited()

                saved = await manager.get_session(OWNER, session.id)
                self.assertEqual(saved.model_settings, high)
                self.assertEqual(saved.revision, current.revision)

    async def test_manager_rejects_stale_inherited_settings(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        low = ModelSettings("model-a", "low")
        high = ModelSettings("model-a", "high")

        async with CodexSessionManager(
            self.root / "state", Path(sys.executable), [workspace]
        ) as manager:
            with patch.object(
                manager, "_models_locked", AsyncMock(return_value=CATALOG)
            ) as catalog:
                await manager.set_model_settings(OWNER, low, profile="default")
                session = await manager.create_session(OWNER, workspace)

                await manager.set_model_settings(
                    OWNER,
                    high,
                    profile="default",
                    expected_settings=low,
                )

                catalog.reset_mock()

                with self.assertRaises(Conflict):
                    await manager.set_model_settings(
                        OWNER,
                        low,
                        profile="default",
                        session_id=session.id,
                        expected_revision=session.revision,
                        expected_settings=low,
                    )

                with self.assertRaises(Conflict):
                    await manager.set_next_effort(
                        OWNER,
                        session.id,
                        "high",
                        profile="default",
                        expected_revision=session.revision,
                        expected_settings=low,
                    )

                with self.assertRaises(Conflict):
                    await manager.set_model_settings(
                        OWNER,
                        low,
                        profile="default",
                        expected_settings=low,
                    )

                catalog.assert_not_awaited()

                saved = await manager.get_session(OWNER, session.id)
                self.assertEqual(saved.revision, session.revision)
                self.assertIsNone(saved.model_settings)
                self.assertIsNone(saved.next_model_settings)
                self.assertEqual(
                    await manager.effective_model_settings(OWNER, saved),
                    high,
                )

    async def test_manager_stale_update_preserves_next_effort(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        low = ModelSettings("model-a", "low")
        high = ModelSettings("model-a", "high")

        async with CodexSessionManager(
            self.root / "state", Path(sys.executable), [workspace]
        ) as manager:
            with patch.object(
                manager, "_models_locked", AsyncMock(return_value=CATALOG)
            ):
                await manager.set_model_settings(OWNER, low, profile="default")
                session = await manager.create_session(OWNER, workspace)

                await manager.set_next_effort(
                    OWNER,
                    session.id,
                    "high",
                    profile="default",
                    expected_revision=session.revision,
                    expected_settings=low,
                )

                current = await manager.get_session(OWNER, session.id)
                self.assertEqual(current.next_model_settings, high)

                with self.assertRaises(Conflict):
                    await manager.set_next_effort(
                        OWNER,
                        session.id,
                        None,
                        profile="default",
                        expected_revision=session.revision,
                        expected_settings=low,
                    )

                with self.assertRaises(Conflict):
                    await manager.set_model_settings(
                        OWNER,
                        low,
                        profile="default",
                        session_id=session.id,
                        expected_revision=session.revision,
                        expected_settings=low,
                    )

                saved = await manager.get_session(OWNER, session.id)
                self.assertEqual(saved.next_model_settings, high)
                self.assertEqual(saved.revision, current.revision)

    async def test_manager_snapshots_and_blocks_changes_while_running(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        entered = asyncio.Event()
        proceed = asyncio.Event()
        received = []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                received.append((kwargs["model"], kwargs["reasoning_effort"]))
                self.kwargs = kwargs
                self.reported_model = kwargs["model"]
                self.reported_effort = kwargs["reasoning_effort"]
                self.thread_id = "thread"
                self.terminal_status = "completed"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def stream(self, text, *, resume=None):
                await self.kwargs["on_thread_ready"](self.thread_id)
                await self.kwargs["on_turn_started"]("turn")
                entered.set()
                await proceed.wait()
                yield {"method": "turn/completed"}

        async with CodexSessionManager(
            self.root / "state", Path(sys.executable), [workspace]
        ) as manager:
            with patch.object(
                manager, "_models_locked", AsyncMock(return_value=CATALOG)
            ):
                await manager.set_model_settings(
                    OWNER, ModelSettings("model-a", "low"), profile="default"
                )
                session = await manager.create_session(OWNER, workspace)
                await manager.set_next_effort(
                    OWNER, session.id, "high", profile="default"
                )
                with patch("agent_coder.codex.manager.CodexClient", FakeClient):
                    from agent_coder.codex.limits import QuotaAction, QuotaDecision

                    async def quota_available():
                        return QuotaDecision(QuotaAction.ALLOW, 100, "quota_available")

                    manager._quota_decision_locked = quota_available

                    handle = await manager.submit(
                        OWNER, session.id, "test", request_id="r"
                    )
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        with self.assertRaises(Conflict):
                            await manager.set_model_settings(
                                OWNER,
                                ModelSettings("model-b", "medium"),
                                profile="default",
                            )
                        manager.model = "legacy-mutated"
                    finally:
                        proceed.set()
                    task = await handle.wait()
                self.assertEqual(task.status, TaskStatus.COMPLETED)
                self.assertEqual(received, [("model-a", "high")])
                self.assertEqual(task.model_settings, ModelSettings("model-a", "high"))
                self.assertEqual(task.reported_model, "model-a")
                self.assertIsNone(
                    (await manager.get_session(OWNER, session.id)).next_model_settings
                )
                self.assertEqual(
                    await manager.model_defaults(OWNER), ModelSettings("model-a", "low")
                )
