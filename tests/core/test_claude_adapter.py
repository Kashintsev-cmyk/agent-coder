from pathlib import Path

import pytest

from agent_coder.core.adapters.base import RunRequest, read_events
from agent_coder.core.adapters.claude import ClaudeAdapter

FIXTURES = Path(__file__).parent / "fixtures"


def events(name):
    with (FIXTURES / f"claude_{name}.jsonl").open(encoding="utf-8") as lines:
        return list(read_events(ClaudeAdapter(), lines))


def kinds(items):
    return [item.kind for item in items]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path.resolve()


def test_success():
    got = events("success")
    assert kinds(got) == [
        "session",
        "activity",
        "activity",
        "message",
        "usage",
        "done",
    ]
    assert [item.text for item in got[1:3]] == ["thinking", "running"]
    assert not got[1].data and not got[2].data
    assert "SECRET" not in repr(got)
    assert got[4].data["output_tokens"] == 5 and got[4].data["cost_usd"] == 0.01
    assert got[5].text == "Готово."


def test_auth_error_despite_success_subtype():
    got = events("auth_error")
    assert kinds(got) == ["session", "usage", "error"]
    assert got[-1].text == "Not logged in · Please run /login"
    assert got[-1].data["api_error"] == "no_credential"


def test_truncated_stream_is_a_failure():
    got = events("truncated")
    assert "done" not in kinds(got)
    assert kinds(got)[-1] == "error"


def test_unknown_types_and_garbage_are_skipped():
    assert kinds(events("unknown_type")) == ["session", "usage", "done"]


def test_resume(home):
    request = RunRequest(home, "дальше", resume_id="11111111", model="sonnet")
    argv = ClaudeAdapter().command(request).argv
    assert argv[argv.index("--resume") + 1] == "11111111"
    assert argv[argv.index("--model") + 1] == "sonnet"
    got = events("resume")
    assert got[0].data["session_id"] == got[-1].data["session_id"]


def test_command_is_clean(home, monkeypatch):
    for key in ("TELEGRAM_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(key, "PRIVATE")
    command = ClaudeAdapter().command(RunRequest(home, "-x секретная задача"))
    assert command.argv[:5] == [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    assert command.stdin == "-x секретная задача"
    assert command.stdin not in command.argv
    assert "--resume" not in command.argv and "--model" not in command.argv
    assert "PRIVATE" not in command.env.values()
    assert command.state_dir == home / ".agent-coder" / "claude"
    assert command.env["CLAUDE_CONFIG_DIR"] == str(command.state_dir)
    assert command.state_dir.is_dir()


def test_option_like_resume_id_refused(home):
    with pytest.raises(ValueError):
        ClaudeAdapter().command(RunRequest(home, "x", resume_id="--help"))


def test_effort_flag_and_validation():
    import pytest

    from agent_coder.core.adapters.base import RunRequest
    from agent_coder.core.adapters.claude import ClaudeAdapter

    ws = Path("/home/botuser/bots/autonomy-sandbox")
    argv = ClaudeAdapter().command(RunRequest(ws, "x", effort="high")).argv
    assert argv[argv.index("--effort") + 1] == "high"
    with pytest.raises(ValueError):
        ClaudeAdapter().command(RunRequest(ws, "x", effort="--evil"))


def test_parse_claude_help():
    from agent_coder.core.adapters.claude import parse_help

    text = (
        "  --effort <level>      Effort level for the current session\n"
        "                        (low, medium, high, xhigh, max)\n"
        "  --model <model>       Model for the current session. Use an\n"
        "                        alias for the latest model (e.g.\n"
        "                        'fable', 'opus', or 'sonnet') or a\n"
    )
    models = parse_help(text)
    assert [m.slug for m in models] == ["fable", "opus", "sonnet", "haiku"]
    assert models[0].efforts == ("low", "medium", "high", "xhigh", "max")
    assert parse_help("nothing useful") == []
