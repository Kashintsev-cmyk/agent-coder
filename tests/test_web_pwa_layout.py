"""Страж PWA-каркаса и UI-паттернов (NEXT_STEPS P1.1/P1.2)."""

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "agent_coder" / "web"


def test_index_viewport_and_apple_metas():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "viewport-fit=cover" in html
    assert "apple-mobile-web-app-capable" in html
    assert "apple-mobile-web-app-status-bar-style" in html


def test_style_uses_dvh_and_safe_area():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "100dvh" in css
    assert "env(safe-area-inset-top)" in css
    assert "env(safe-area-inset-bottom)" in css


def test_full_height_chat_layout():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.app\s*\{[^}]*height:\s*100dvh", css)
    assert re.search(r"\.app\s*\{[^}]*display:\s*flex", css)
    assert re.search(r"\.workspace\s*\{[^}]*display:\s*flex", css)
    assert re.search(r"\.chat-main\s*\{[^}]*flex:\s*1", css)
    assert re.search(r"\.stream\s*\{[^}]*flex:\s*1", css)
    assert re.search(r"\.stream\s*\{[^}]*overflow-y:\s*auto", css)
    assert "overflow: hidden" in css


def test_mobile_sidebar_layout():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "@media (max-width: 760px)" in css
    assert (
        "@media (max-width: 760px), (display-mode: standalone) and (pointer: coarse)"
        in css
    )
    assert re.search(
        r"\.sidebar\s*\{[^}]*position:\s*absolute;[^}]*display:\s*none;", css
    )


def test_message_copy_and_scroll_down():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "navigator.clipboard.writeText" in js
    assert "scroll-to-bottom" in js
    assert "prefers-reduced-motion" in js


def test_streaming_and_typing():
    """P1.3: прогресс + стриминг assistant-чанков."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "appendAssistantChunk" in js, (
        "assistant-чанки должны склеиваться в один пузырь"
    )
    assert "showTyping" in js and "hideTyping" in js, "нужен индикатор прогресса"
    assert 'item.type === "tool_phase"' in js, "прогресс должен показывать этап работы"
    assert 'document.createElement("details")' in js, "журнал свёрнут по умолчанию"
    assert 'item.type === "tool_result"' not in js, "сырой вывод не нужен в чате"
    assert "resetTaskUi" in js, "state между задачами должен сбрасываться"
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".typing" in css
    assert "prefers-reduced-motion" in css, "typing-анимация должна уважать reduce"


def test_chat_search_and_session_stats():
    """Поиск по чату и статистика сессии без метрик в ленте."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "applyChatSearch" in js
    assert "moveChatSearch" in js
    assert "chat-search-hit" in js
    assert "appendTaskStats" not in js
    assert all(name not in js for name in ("taskInput", "taskOutput", "taskCost"))
    assert "updateStats" in js
    assert "session-stats-bar" in js
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="chat-search"' in html
    assert 'id="chat-search-input"' in html
    assert 'id="chat-search-toggle"' in html
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".chat-search" in css
    assert "mark.chat-search-hit" in css
    assert ".task-stats" not in css
    assert ".session-stats" in css


def test_sidebar_drawer():
    """Drawer-сайдбар: collapsed (desktop) + open (mobile) + overlay."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="sessions-sidebar"' in html
    assert 'id="sidebar-toggle"' in html
    assert 'id="sidebar-overlay"' in html
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".sidebar.collapsed" in css
    assert ".sidebar.open" in css
    assert ".sidebar-overlay" in css
    assert re.search(r"\.sidebar\.open\s*\{\s*display:\s*flex;", css)
    assert "translateX(-100%)" not in css
    assert "translateX(var(--sidebar-w))" not in css
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "sidebar-toggle" in js
    assert "sidebar-overlay" in js
    assert "sidebar-collapsed" in js


def test_composer_toolbar_and_stats():
    """Композер: модель, web-search, reasoning + бар статистики."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="model-select"' in html
    assert 'id="web-search-toggle"' in html
    assert 'id="reasoning-select"' in html
    assert 'id="session-stats-bar"' in html
    assert 'id="stat-in"' in html
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "loadModels" in js
    assert "toggleWebSearch" in js
    assert "if (!text || !String(text).trim()) return;" in js


def test_composer_preserves_stats_and_exposes_one_attachment_picker():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")

    assert html.index('id="prompt-form"') < html.index('id="session-stats-bar"')
    composer = html.split('id="prompt-form"', 1)[1].split("</form>", 1)[0]
    assert composer.count('type="file"') == 1
    assert 'aria-controls="prompt-attachment"' in composer
    assert 'accept="image/*,.md,.txt,.markdown' in composer
    assert "height: var(--visible-height, 100dvh)" in css
    assert "window.visualViewport" in js


def test_standalone_portrait_uses_full_height_even_with_text_input_focused():
    css = (WEB / "style.css").read_text(encoding="utf-8")
    _, touch = css.split("@media (display-mode: standalone) and (pointer: coarse) {", 1)
    assert re.search(r"\.app\s*\{[^}]*position:\s*static;[^}]*height:\s*100dvh;", touch)
    _, standalone = css.split(
        "@media (display-mode: standalone) and (pointer: coarse) and (orientation: portrait)",
        1,
    )
    assert re.search(r"html,\s*body,\s*\.app\s*\{\s*height:\s*100vh;", standalone)
    assert ":focus" not in standalone


def test_composer_groups_attachments_and_keeps_settings_in_one_panel():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    panel, toolbar = html.split('<div class="composer-toolbar">', 1)
    settings = panel.split('id="settings-panel"', 1)[1]
    assert 'id="model-select"' in settings
    assert 'id="codex-access"' in settings
    previews = settings.split('class="prompt-attachments"', 1)[1].split(
        'id="prompt"', 1
    )[0]
    assert 'id="prompt-file-preview"' in previews
    assert 'id="prompt-image-preview"' in previews
    assert 'id="composer-summary"' in toolbar


def test_pwa_shell_assets_are_public_and_present():
    import json

    from agent_coder.web import PUBLIC_ASSETS

    manifest = json.loads((WEB / "manifest.webmanifest").read_text(encoding="utf-8"))
    icon_paths = {icon["src"] for icon in manifest["icons"]}
    assert any(icon["purpose"] == "maskable" for icon in manifest["icons"])
    shell = (WEB / "sw.js").read_text(encoding="utf-8")
    assets = icon_paths | {
        "/icons/apple-touch-icon-180.png",
        "/vendor/prism.min.js",
        "/vendor/prism-vsc-dark-plus.min.css",
    }
    for asset in assets:
        assert asset in PUBLIC_ASSETS
        assert (WEB / asset.lstrip("/")).is_file()
        assert asset in shell
