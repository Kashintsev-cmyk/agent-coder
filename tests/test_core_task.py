from agent_coder.core.service import Outcome
from agent_coder.telegram.core_task import summary


def test_reply_only_has_no_report():
    assert summary(Outcome("s", "ответ")) == ""


def test_committed_and_pushed():
    out = Outcome("s", "ok", ["a.py"], "passed", "", "abcdef1234", "pushed")
    text = summary(out)
    assert "Изменено файлов: 1 — a.py" in text and "Тесты прошли" in text
    assert "Коммит abcdef1" in text and "GitHub" in text


def test_failed_checks_and_push_error():
    out = Outcome("s", "", ["a.py"], "failed", "E")
    assert "Тесты падают, коммит не сделан" in summary(out)
    out = Outcome("s", "", ["a.py"], "not_run", "нет .venv", "abc", None, "offline")
    text = summary(out)
    assert (
        "Тесты не запускались: нет .venv" in text and "Push не прошёл: offline" in text
    )


def test_error_with_lost_session():
    text = summary(Outcome("s", "", error="No conversation found"), restarted=True)
    assert "Ошибка агента" in text and "начнёт новый" in text


def test_usage_line_claude_and_codex():
    from agent_coder.telegram.core_task import usage_line

    claude = usage_line(
        {
            "input_tokens": 100,
            "cache_creation_input_tokens": 900,
            "cache_read_input_tokens": 7812,
            "output_tokens": 5205,
            "cost_usd": 0.4,
        }
    )
    assert claude == "📊 За диалог · Вход 1 000 · Кэш 7 812 · Выход 5 205 · ≈ $0.40"
    codex = usage_line(
        {"input_tokens": 20000, "cached_input_tokens": 3711, "output_tokens": 5}
    )
    assert codex == "📊 За диалог · Вход 16 289 · Кэш 3 711 · Выход 5"
    assert usage_line({}) == ""


def test_small_cost_is_not_rounded_to_zero():
    from agent_coder.telegram.core_task import usage_line

    def cost(value):
        return usage_line({"output_tokens": 1, "cost_usd": value}).rsplit("≈ ", 1)[1]

    assert cost(0.4) == "$0.40"
    assert cost(0.01) == "$0.01"
    assert cost(0.0043) == "$0.004"
    assert cost(0.00042) == "$0.0004"
    assert cost(0.00001) == "< $0.0001"


def test_rules_ask_agent_not_to_mention_commits():
    from agent_coder.core.adapters.base import AGENT_RULES

    assert "Не упоминай в ответе коммиты и push" in AGENT_RULES


def test_cancelled_summary_reports_uncommitted_edits():
    out = Outcome("s", "", ["a.py"], error="Остановлено пользователем", cancelled=True)
    text = summary(out)
    assert text.startswith("⏹ Остановлено.")
    assert "Не закоммичено" in text and "a.py" in text
    assert "Ошибка агента" not in text
    assert summary(Outcome("s", "", cancelled=True)) == "⏹ Остановлено."


def test_cancel_without_running_task():
    from agent_coder.telegram import core_task

    assert core_task.cancel(424242) is False
