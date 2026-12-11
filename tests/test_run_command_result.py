"""Структурированный результат run_command."""

import importlib

import pytest

from agent_coder.agent.modes import Mode
from agent_coder.shell_runner import ShellResult
from agent_coder.tools.registry import ToolContext, ToolStatus

run_command = importlib.import_module("agent_coder.tools.run_command")


@pytest.mark.asyncio
async def test_run_command_passes_clean_env(monkeypatch, tmp_path):
    captured: dict = {}

    async def fake_run_shell(command, **kwargs):
        captured.update(kwargs)
        return ShellResult(returncode=0, stdout="ok", stderr="")

    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setenv("PATH", "/trusted/bin:/usr/bin")
    monkeypatch.setattr(run_command, "run_shell", fake_run_shell)
    await run_command._execute(
        {"command": "echo ok"},
        ToolContext(workspace=str(tmp_path), mode=Mode.ACT),
    )

    assert captured["env"].get("PATH") == "/trusted/bin:/usr/bin"
    assert "OPENAI_API_KEY" not in captured["env"]
    assert captured["cwd"] == str(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "expected"), [("false | true", 1), ("true | true", 0)]
)
async def test_run_command_pipeline_status(tmp_path, command, expected):
    result = await run_command._execute(
        {"command": command}, ToolContext(workspace=str(tmp_path), mode=Mode.PLAN)
    )
    assert result.exit_code == expected
    assert result.status == (
        ToolStatus.ERROR if expected else ToolStatus.SUCCESS_EFFECT_UNKNOWN
    )


@pytest.mark.asyncio
async def test_run_command_keeps_sibling_project_readable(monkeypatch, tmp_path):
    workspace = tmp_path / "project"
    neighbor = tmp_path / "neighbor"
    workspace.mkdir()
    neighbor.mkdir()
    (neighbor / "README.md").write_text("sibling project remains readable")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    result = await run_command._execute(
        {"command": "cat ../neighbor/README.md"},
        ToolContext(workspace=str(workspace), mode=Mode.ACT),
    )

    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    assert "sibling project remains readable" in result.output


@pytest.mark.asyncio
async def test_nonzero_exit_code_is_error(monkeypatch, tmp_path):
    async def fake_run_shell(*args, **kwargs):
        return ShellResult(returncode=7, stdout="", stderr="failed")

    monkeypatch.setattr(run_command, "run_shell", fake_run_shell)
    result = await run_command._execute(
        {"command": "false"},
        ToolContext(workspace=str(tmp_path), mode=Mode.ACT),
    )

    assert result.status == ToolStatus.ERROR
    assert result.exit_code == 7
    assert "exit code: 7" in result.output


@pytest.mark.asyncio
async def test_successful_read_only_command_has_no_change(monkeypatch, tmp_path):
    async def fake_run_shell(*args, **kwargs):
        return ShellResult(returncode=0, stdout="listing", stderr="")

    monkeypatch.setattr(run_command, "run_shell", fake_run_shell)
    result = await run_command._execute(
        {"command": "ls"},
        ToolContext(workspace=str(tmp_path), mode=Mode.ACT),
    )

    assert result.status == ToolStatus.SUCCESS_NO_CHANGE
    assert result.exit_code == 0
    assert "listing" in result.output


@pytest.mark.asyncio
async def test_successful_mutating_command_effect_is_unverified(monkeypatch, tmp_path):
    async def fake_run_shell(*args, **kwargs):
        return ShellResult(returncode=0, stdout="done", stderr="")

    monkeypatch.setattr(run_command, "run_shell", fake_run_shell)
    result = await run_command._execute(
        {"command": "python script.py"},
        ToolContext(workspace=str(tmp_path), mode=Mode.ACT),
    )

    assert result.status == ToolStatus.SUCCESS_EFFECT_UNKNOWN
    assert result.exit_code == 0


@pytest.mark.asyncio
async def test_timeout_preserves_partial_stdout_and_stderr(monkeypatch, tmp_path):
    async def fake_run_shell(*args, **kwargs):
        return ShellResult(
            returncode=-1,
            stdout="partial stdout",
            stderr="partial stderr",
            timed_out=True,
            error="таймаут",
        )

    monkeypatch.setattr(run_command, "run_shell", fake_run_shell)
    result = await run_command._execute(
        {"command": "long-running-command"},
        ToolContext(workspace=str(tmp_path), mode=Mode.ACT),
    )

    assert result.status == ToolStatus.ERROR
    assert "таймаут" in result.output
    assert "partial stdout" in result.output
    assert "partial stderr" in result.output


@pytest.mark.asyncio
async def test_truncated_output_is_explicit_and_discourages_identical_rerun(
    monkeypatch, tmp_path
):
    async def fake_run_shell(*args, **kwargs):
        assert kwargs["max_bytes"] == run_command.MAX_OUTPUT
        return ShellResult(
            returncode=0,
            stdout="captured output",
            stderr="",
            stdout_truncated=True,
        )

    monkeypatch.setattr(run_command, "run_shell", fake_run_shell)
    result = await run_command._execute(
        {"command": "large-command"},
        ToolContext(workspace=str(tmp_path), mode=Mode.ACT),
    )

    assert "captured output" in result.output
    assert "ВЫВОД ОБРЕЗАН" in result.output
    assert "Хвост не передан" in result.output
    assert "используй search, read_file" in result.output
    assert "Для другого безопасного read-only результата" in result.output
    assert "Не повторяй команды с возможными побочными эффектами" in result.output
