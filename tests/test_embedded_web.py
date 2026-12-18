"""Embedded web server lifecycle inside the bot process."""

import asyncio
import socket

import pytest

import agent_coder.config as cfg
from agent_coder.telegram import bot as bot_mod


def _enable(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    monkeypatch.setattr(cfg, "WEB_EMBEDDED", True)
    monkeypatch.setattr(cfg, "WEB_HOST", "127.0.0.1")
    monkeypatch.setattr(cfg, "WEB_PORT", str(port))


def test_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "WEB_EMBEDDED", False)
    assert asyncio.run(bot_mod._start_embedded_web()) is None


def test_starts_and_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch, 0)

    async def scenario() -> None:
        runner = await bot_mod._start_embedded_web()
        assert runner is not None
        assert runner.addresses
        await runner.cleanup()

    asyncio.run(scenario())


def test_busy_port_does_not_crash_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        _enable(monkeypatch, busy.getsockname()[1])
        assert asyncio.run(bot_mod._start_embedded_web()) is None
