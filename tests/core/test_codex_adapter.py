import json
from pathlib import Path

from agent_coder.core.adapters.base import RunRequest, read_events
from agent_coder.core.adapters.codex import CodexAdapter

WS = Path("/home/botuser/bots/autonomy-sandbox")


def lines(*events):
    return [json.dumps(e) for e in events]


def test_new_task_command():
    cmd = CodexAdapter().command(RunRequest(WS, "сделай"))
    assert cmd.argv[:4] == ["codex", "exec", "-C", str(WS)]
    assert "--json" in cmd.argv and cmd.argv[-1] == "-" and "resume" not in cmd.argv
    assert cmd.stdin.endswith("сделай") and "git commit" in cmd.stdin
    assert cmd.env["CODEX_HOME"].endswith(".agent-coder/codex")


def test_resume_command():
    cmd = CodexAdapter().command(RunRequest(WS, "дальше", resume_id="th_1"))
    i = cmd.argv.index("resume")
    assert cmd.argv[i + 1 :] == [
        "--json",
        "--dangerously-bypass-approvals-and-sandbox",
        "th_1",
        "-",
    ]


def test_success_stream():
    events = list(
        read_events(
            CodexAdapter(),
            lines(
                {"type": "thread.started", "thread_id": "th_1"},
                {"type": "turn.started"},
                {"type": "item.started", "item": {"type": "command_execution"}},
                {"type": "error", "message": "Reconnecting... 1/5"},
                {"type": "item.started", "item": {"type": "file_change"}},
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Готово"},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
                {"type": "something.new"},
            ),
        )
    )
    kinds = [e.kind for e in events]
    assert kinds == [
        "session",
        "activity",
        "activity",
        "activity",
        "message",
        "usage",
        "done",
    ]
    assert events[0].data["session_id"] == "th_1"
    assert [e.text for e in events[1:4]] == ["running", "retrying", "editing"]


def test_failed_and_truncated():
    failed = list(
        read_events(
            CodexAdapter(),
            lines({"type": "turn.failed", "error": {"message": "quota exceeded"}}),
        )
    )
    assert failed[-1].kind == "error" and failed[-1].text == "quota exceeded"
    cut = list(
        read_events(CodexAdapter(), lines({"type": "thread.started", "thread_id": "t"}))
    )
    assert cut[-1].kind == "error"


def test_effort_and_verbosity_flags():
    import pytest

    argv = (
        CodexAdapter()
        .command(RunRequest(WS, "x", resume_id="th_1", effort="xhigh", verbosity="low"))
        .argv
    )
    assert "model_reasoning_effort=xhigh" in argv and "model_verbosity=low" in argv
    assert argv.index("model_verbosity=low") < argv.index("resume")
    with pytest.raises(ValueError):
        CodexAdapter().command(RunRequest(WS, "x", verbosity="--evil"))


def test_parse_codex_catalog():
    from agent_coder.core.adapters.codex import parse_catalog

    text = json.dumps(
        {
            "models": [
                {
                    "slug": "gpt-a",
                    "display_name": "GPT-A",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "ultra"},
                    ],
                    "default_reasoning_level": "low",
                    "support_verbosity": True,
                    "default_verbosity": "medium",
                    "context_window": 500000,
                },
                {"slug": "hidden", "visibility": "hide"},
            ]
        }
    )
    (model,) = parse_catalog(text)
    assert model.slug == "gpt-a" and model.efforts == ("low", "ultra")
    assert model.default_effort == "low" and model.verbosity
    assert model.context_window == 500000
