"""Тесты HTML-рендера сообщений для Telegram."""

from __future__ import annotations

from agent_coder.llm.types import ToolCall, Usage
from agent_coder.telegram import renderer


class TestRenderToolCall:
    def test_known_tool_icon(self):
        tc = ToolCall(id="1", name="read_file", arguments={"path": "a.py"})
        out = renderer.render_tool_call(tc)
        assert "📖" in out
        assert "read_file" in out

    def test_unknown_tool_fallback_icon(self):
        tc = ToolCall(id="1", name="mystery", arguments={})
        assert "🔧" in renderer.render_tool_call(tc)

    def test_html_escaped(self):
        tc = ToolCall(id="1", name="x", arguments={"k": "<b>"})
        out = renderer.render_tool_call(tc)
        assert "<b>" not in out.replace("<b>", "", 1) or "&lt;" in out


class TestRenderToolResult:
    def test_success_mark(self):
        tc = ToolCall(id="1", name="x")
        assert "✓" in renderer.render_tool_result(tc, "готово")

    def test_error_mark(self):
        tc = ToolCall(id="1", name="x")
        assert "✗" in renderer.render_tool_result(tc, "Ошибка: нет файла")

    def test_preview_truncated(self):
        tc = ToolCall(id="1", name="x")
        out = renderer.render_tool_result(tc, "a" * 200)
        assert "…" in out

    def test_only_first_line(self):
        tc = ToolCall(id="1", name="x")
        out = renderer.render_tool_result(tc, "первая\nвторая")
        assert "вторая" not in out

    def test_read_file_shows_line_range(self):
        """read_file: в чате виден диапазон, а не обрезанный путь."""
        tc = ToolCall(id="1", name="read_file")
        out = renderer.render_tool_result(
            tc, "очень/длинный/путь/к/файлу.py (строки 2001-4000 из 9000):\n  1│ x"
        )
        assert "2001-4000" in out
        assert "9000" in out
        assert "путь" not in out

    def test_read_file_to_end_marked(self):
        tc = ToolCall(id="1", name="read_file")
        out = renderer.render_tool_result(tc, "a.py (строки 1-3 из 3):\n  1│ x")
        assert "до конца" in out


class TestRenderUsage:
    def test_basic(self):
        out = renderer.render_usage(Usage(input_tokens=10, output_tokens=5))
        assert "in 10" in out
        assert "out 5" in out

    def test_with_cache(self):
        out = renderer.render_usage(
            Usage(input_tokens=10, output_tokens=5, cache_read_tokens=3)
        )
        assert "cache 3" in out


class TestRenderAssistantText:
    def test_prefix_and_escape(self):
        out = renderer.render_assistant_text("<b>важно</b>")
        assert out.startswith("⏺ ")
        assert "&lt;b&gt;" in out


class TestRenderCompression:
    def _comp(self, before=90000, after=18000, mb=40, ma=10, n=1, threshold=0):
        from agent_coder.agent.compression import CompressionResult

        return CompressionResult(
            messages_before=mb,
            messages_after=ma,
            tokens_before=before,
            tokens_after=after,
            summary_count=n,
            compression_threshold=threshold,
        )

    def test_shows_token_flow(self):
        out = renderer.render_compression(self._comp())
        assert "История сжата" in out
        assert "оценка 90k → 18k токенов" in out
        assert "токенов" in out

    def test_shows_model_specific_threshold_separately(self):
        out = renderer.render_compression(self._comp(threshold=250000))
        assert "порог сжатия 250k токенов" in out
        assert "оценка 90k → 18k токенов" in out

    def test_shows_message_counts_and_index(self):
        out = renderer.render_compression(self._comp(mb=40, ma=10, n=3))
        assert "40 → 10 сообщений" in out
        assert "сжатие #3" in out

    def test_small_numbers_not_scaled(self):
        out = renderer.render_compression(self._comp(before=900, after=120))
        assert "900" in out
        assert "120" in out
        assert "0k" not in out


def test_tool_icon_known_and_fallback():
    from agent_coder.telegram.renderer import tool_icon

    assert tool_icon("read_file") == "📖"
    assert tool_icon("run_command") == "⚡"
    assert tool_icon("totally-made-up") == "🔧"
