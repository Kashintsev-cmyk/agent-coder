from agent_coder.core.service import Outcome
from agent_coder.telegram.claude_task import summary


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
