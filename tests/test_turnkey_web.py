"""«Под ключ» в вебе: маршрутизация, маршрут кнопок и безопасный фронтенд."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_coder.web as web_mod
from agent_coder.config import config


def _session(workspace: str, chat: int) -> SimpleNamespace:
    return SimpleNamespace(workspace=workspace, chat_id=chat)


def test_auto_mode_in_web(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_coder.telegram.handlers import turnkey as tk

    monkeypatch.delenv("AGENT_CODER_TURNKEY", raising=False)
    owner = config.TELEGRAM_USER_ID
    wanted = web_mod._turnkey_wanted
    monkeypatch.setattr(tk, "is_production", lambda path: path.name == "prod")
    assert not wanted(_session("/b/prod", owner), "исправь ошибку")  # type: ignore[arg-type]
    assert not wanted(_session("/b/prod", owner), "исправь ошибку прямо в проекте")  # type: ignore[arg-type]
    assert not wanted(_session("/b/dev", owner), "исправь ошибку")  # type: ignore[arg-type]
    assert wanted(_session("/b/dev", owner), "исправь ошибку под ключ")  # type: ignore[arg-type]
    assert not wanted(_session("/b/prod", owner), "почему падает CI?")  # type: ignore[arg-type]
    assert not wanted(_session("/b/app--fix-1", owner), "исправь под ключ")  # type: ignore[arg-type]
    monkeypatch.setenv("AGENT_CODER_TURNKEY", "0")
    assert not wanted(_session("/b/prod", owner), "исправь под ключ")  # type: ignore[arg-type]


def test_turnkey_route_registered() -> None:
    app = web_mod.create_app()
    paths = {
        r.resource.canonical for r in app.router.routes() if r.resource is not None
    }
    assert "/api/turnkey/{slug}/{action}" in paths


def test_frontend_renders_report_without_html() -> None:
    js = (Path(web_mod.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    start = js.index("function renderTurnkey(")
    block = js[start : js.index("async function pollEvents()")]
    assert "textContent" in block and "innerHTML" not in block
    assert '"turnkey_report"' in js
