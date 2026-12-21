"""Offline tests for public Codex reasoning summaries."""

import pytest

from agent_coder.codex.reasoning import extract_summary


def completed(item):
    return {
        "method": "item/completed",
        "params": {"item": item},
    }


def test_completed_summary():
    event = completed(
        {
            "type": "reasoning",
            "id": "reasoning-1",
            "summary": ["Проверяю конфигурацию", "Причина найдена"],
            "content": ["private reasoning"],
        }
    )
    assert extract_summary(event) == ("Проверяю конфигурацию\n\nПричина найдена")


def test_raw_reasoning_ignored():
    assert (
        extract_summary(
            {
                "method": "item/reasoning/textDelta",
                "params": {"delta": "private reasoning"},
            }
        )
        == ""
    )


def test_summary_delta_not_duplicated():
    assert (
        extract_summary(
            {
                "method": "item/reasoning/summaryTextDelta",
                "params": {"delta": "partial summary"},
            }
        )
        == ""
    )


def test_command_output_ignored():
    assert (
        extract_summary(
            completed(
                {
                    "type": "commandExecution",
                    "summary": ["internal command"],
                }
            )
        )
        == ""
    )


@pytest.mark.parametrize(
    "summary",
    [
        None,
        "",
        {},
        [],
        [" ", None, 123],
    ],
)
def test_invalid_summary(summary):
    assert (
        extract_summary(
            completed(
                {
                    "type": "reasoning",
                    "summary": summary,
                }
            )
        )
        == ""
    )


def test_invalid_params():
    assert (
        extract_summary(
            {
                "method": "item/completed",
                "params": [],
            }
        )
        == ""
    )


def test_invalid_item():
    assert extract_summary(completed("invalid")) == ""


def test_summary_size_bounded():
    text = extract_summary(
        completed(
            {
                "type": "reasoning",
                "summary": ["x" * 50000],
            }
        )
    )
    assert text
    assert len(text.encode("utf-8")) <= 12000
