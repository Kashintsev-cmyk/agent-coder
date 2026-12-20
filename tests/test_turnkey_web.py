"""Веб-обёртка «под ключ»: маршрут через ядро, кнопки и безопасный фронтенд."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_coder.web as web_mod
from agent_coder import turnkey as core
from agent_coder.config import config


def _session(workspace: str, chat: int) -> SimpleNamespace:
    return SimpleNamespace(workspace=workspace, chat_id=chat)


def test_web_uses_core_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(core.TURNKEY_ENV, raising=False)
    owner = config.TELEGRAM_USER_ID
    route = web_mod._route
    assert route(_session("/b/dev", owner), "исправь ошибку").mode == "direct"  # type: ignore[arg-type]
    assert route(_session("/b/dev", owner), "исправь под ключ").mode == "direct"  # type: ignore[arg-type]
    assert route(_session("/b/dev", owner), "исправь в отдельной копии").mode == "copy"  # type: ignore[arg-type]
    assert (
        route(_session("/b/dev", owner + 1), "исправь в отдельной копии").mode
        == "direct"
    )  # type: ignore[arg-type]
    assert route(_session("/b/dev", owner), "почему падает CI?").mode == "direct"  # type: ignore[arg-type]
    monkeypatch.setenv(core.TURNKEY_ENV, "0")
    assert (
        route(_session("/b/dev", owner), "исправь в отдельной копии").mode == "direct"
    )  # type: ignore[arg-type]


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
    assert 'action === "push"' in block


def test_push_available_in_web_git_menu() -> None:
    html = (Path(web_mod.__file__).parent / "web" / "index.html").read_text(
        encoding="utf-8"
    )
    assert '<option value="push">' in html
    bridge = Path(web_mod.__file__).parent / "telegram" / "codex_bridge.py"
    assert '"push"' in bridge.read_text(encoding="utf-8")


def test_codex_web_tasks_use_core() -> None:
    bridge = Path(web_mod.__file__).parent / "telegram" / "codex_bridge.py"
    code = bridge.read_text(encoding="utf-8")
    assert "tk.route(" in code and "tk.run(" in code and "turnkey_report" in code
