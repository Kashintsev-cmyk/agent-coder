"""Страж PWA-каркаса (NEXT_STEPS P1.1): 100dvh + safe-area + full-height чат.

Не даёт откатить фиксы «композер задран вверх» и «страница скроллится целиком».
Эталон паттерна — chat_bot/web/style.css (.app/.messages/.composer).
"""

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "agent_coder" / "web"


def test_index_viewport_and_apple_metas():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "viewport-fit=cover" in html, "без него env(safe-area-inset-*) = 0 на iOS"
    assert "apple-mobile-web-app-capable" in html, (
        "иначе iOS откроет PWA в Safari, не standalone"
    )
    assert "apple-mobile-web-app-status-bar-style" in html


def test_style_uses_dvh_and_safe_area():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "100dvh" in css, "PWA standalone требует dvh, не голый vh"
    assert "env(safe-area-inset-top)" in css
    assert "env(safe-area-inset-bottom)" in css


def test_full_height_chat_layout():
    """Страница не скроллится; .messages — единственный скролл-контейнер.

    Паттерн Codex CLI web / OpenHands / chat_bot: .shell — 100dvh flex-колонка,
    чат заполняет остаток, композер прибит к низу.
    """
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.shell\s*\{[^}]*height:\s*100dvh", css), (
        "shell должен занимать весь вьюпорт"
    )
    assert re.search(r"\.shell\s*\{[^}]*display:\s*flex", css), (
        "shell должен быть flex-колонкой"
    )
    assert re.search(r"#workspace\s*\{[^}]*flex:\s*1", css), (
        "workspace должен растягиваться"
    )
    assert re.search(r"#workspace\s*\{[^}]*min-height:\s*0", css)
    assert re.search(r"\.messages\s*\{[^}]*flex:\s*1 1 0", css), (
        "messages — единственный скролл-контейнер"
    )
    assert re.search(r"\.messages\s*\{[^}]*min-height:\s*0", css), (
        "без min-height: 0 flex-child не сжимается на iOS"
    )
    assert re.search(r"\.messages\s*\{[^}]*overflow-y:\s*auto", css)
    assert "overflow: hidden" in css, "страница не должна скроллиться"


def test_mobile_hides_sidebar():
    """На мобиле сайдбар скрыт — сессии доступны через dropdown в toolbar."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "@media (max-width: 760px)" in css
    assert re.search(r"\.sidebar\s*\{\s*display:\s*none", css)
