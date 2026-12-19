import pytest

from agent_coder.codex.messages import extract_message


@pytest.mark.parametrize(
    "phase",
    ["commentary", "partial_answer", "final_answer", None],
)
def test_public_message(phase):
    event = {
        "method": "item/completed",
        "params": {
            "item": {
                "type": "agentMessage",
                "id": "message-1",
                "text": "Public message",
                "phase": phase,
            }
        },
    }
    message = extract_message(event)
    assert message is not None
    assert message.item_id == "message-1"
    assert message.text == "Public message"
    assert message.phase == phase


@pytest.mark.parametrize("kind", ["reasoning", "commandExecution", "fileChange"])
def test_ignore_internal_items(kind):
    assert (
        extract_message(
            {
                "method": "item/completed",
                "params": {
                    "item": {
                        "type": kind,
                        "id": "internal",
                        "text": "Internal content",
                    }
                },
            }
        )
        is None
    )


@pytest.mark.parametrize("params", [None, [], {}, {"item": None}])
def test_invalid_event(params):
    assert (
        extract_message(
            {
                "method": "item/completed",
                "params": params,
            }
        )
        is None
    )


def test_unknown_phase():
    message = extract_message(
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "agentMessage",
                    "id": "legacy",
                    "text": "Answer",
                    "phase": "unknown",
                }
            },
        }
    )
    assert message is not None
    assert message.phase is None


@pytest.mark.parametrize(
    ("moderation", "visible"),
    [
        (None, True),
        ({"moderated": False, "display": None}, True),
        ({"moderated": True, "display": None}, False),
        ({"moderated": True, "display": {"mode": "show"}}, True),
        ({"moderated": True, "display": {"mode": "hide"}}, False),
        ({"moderated": True, "display": {"mode": "block"}}, False),
        ({"display": {"mode": "unknown"}}, False),
        ({"display": "invalid"}, False),
        ("invalid", False),
    ],
)
def test_message_moderation(moderation, visible):
    event = {
        "method": "item/completed",
        "params": {
            "item": {
                "type": "agentMessage",
                "id": "message-1",
                "text": "Public message",
                "phase": "commentary",
                "moderation": moderation,
            }
        },
    }
    assert (extract_message(event) is not None) is visible
