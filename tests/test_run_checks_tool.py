"""B9.2h: инструмент run_checks — фиксированные проверки, read-only."""

from __future__ import annotations

from agent_coder.tools.run_checks import run_checks_tool


def test_tool_metadata() -> None:
    assert run_checks_tool.name == "run_checks"
    assert run_checks_tool.read_only is True
    assert run_checks_tool.requires_approval is True
    assert run_checks_tool.parameters == {"type": "object", "properties": {}}


def test_tool_description_matches_scope_and_ci_contract() -> None:
    description = run_checks_tool.description.lower()
    assert "широкий набор" in description
    assert "для узкой правки" in description
    assert "не полный ci" in description
    assert "ruff format" in description
    assert "dependency audit" in description
    assert "сборки пакета" in description


def test_registered_and_allowed_in_plan_audit() -> None:
    from agent_coder.tools import build_registry

    reg = build_registry()
    tool = reg.get("run_checks")
    assert tool is not None
    assert tool in reg.all()


def test_checks_cover_mypy_and_bandit() -> None:
    """mypy и bandit входят в цепочку проверок (как в CI), и они «мягкие»."""
    from agent_coder.tools.run_checks import _CHECKS

    by_tool = {
        ("mypy" if "mypy" in c else "bandit" if "bandit" in c else "other"): (soft)
        for c, _timeout, soft in _CHECKS
    }
    assert "mypy" in by_tool, "mypy отсутствует в _CHECKS"
    assert "bandit" in by_tool, "bandit отсутствует в _CHECKS"
    assert by_tool["mypy"] is True, (
        "mypy должен быть soft (в чужом проекте может не быть)"
    )
    assert by_tool["bandit"] is True, "bandit должен быть soft"


def test_not_configured_detected_for_missing_bandit_config() -> None:
    """Живой probe 2026-11-21: bandit без bandit.yaml → exit=2 + этот текст.

    Без маркера чужой проект получал бы ложный «провал проверки».
    """
    from types import SimpleNamespace

    from agent_coder.tools.run_checks import _is_not_configured

    result = SimpleNamespace(
        stdout="",
        stderr="[main]\tERROR\tbandit.yaml : Could not read config file.",
    )
    assert _is_not_configured(result)


def test_not_configured_detected_for_missing_mypy() -> None:
    from types import SimpleNamespace

    from agent_coder.tools.run_checks import _is_not_configured

    result = SimpleNamespace(stdout="", stderr="bash: mypy: command not found")
    assert _is_not_configured(result)


def test_real_failure_is_not_treated_as_missing_tool() -> None:
    """Настоящая находка bandit/mypy не должна маскироваться под «пропущено»."""
    from types import SimpleNamespace

    from agent_coder.tools.run_checks import _is_not_configured

    result = SimpleNamespace(
        stdout="agent_coder/x.py:3: error: Incompatible return value type",
        stderr="",
    )
    assert not _is_not_configured(result)


def test_pytest_command_has_noconftest() -> None:
    """M3 (8f0cd848): pytest запускается с --noconftest (RCE-вектор закрыт)."""
    from agent_coder.tools.run_checks import _CHECKS

    pytest_cmds = [c for c, _, _soft in _CHECKS if "pytest" in c]
    assert pytest_cmds, "в _CHECKS нет pytest-команды"
    for cmd in pytest_cmds:
        assert "--noconftest" in cmd, cmd
        assert "-p no:cacheprovider" in cmd, cmd


async def test_failed_check_returns_error_status(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from agent_coder.tools import run_checks
    from agent_coder.tools.registry import ToolContext, ToolStatus

    monkeypatch.setattr(run_checks, "_CHECKS", [("pytest", 10, False)])
    (tmp_path / ".venv" / "bin").mkdir(parents=True)

    async def failed_command(*args, **kwargs):
        assert str(tmp_path / ".venv" / "bin" / "pytest") in args[0]
        return SimpleNamespace(
            timed_out=False,
            error=None,
            returncode=1,
            stdout="1 failed",
            stderr="",
        )

    monkeypatch.setattr(run_checks, "run_shell", failed_command)
    result = await run_checks._execute_result({}, ToolContext(workspace=str(tmp_path)))

    assert result.status == ToolStatus.ERROR
    assert result.exit_code == 1
    assert "1 failed" in result.output


async def test_missing_project_venv_fails_without_running_checks(monkeypatch, tmp_path):
    from agent_coder.tools import run_checks
    from agent_coder.tools.registry import ToolContext, ToolStatus

    async def must_not_run(*args, **kwargs):
        raise AssertionError("проверки не должны запускаться без .venv проекта")

    monkeypatch.setattr(run_checks, "run_shell", must_not_run)
    result = await run_checks._execute_result({}, ToolContext(workspace=str(tmp_path)))

    assert result.status == ToolStatus.ERROR
    assert result.exit_code == 1
    assert ".venv" in result.output
    assert "не запускались" in result.output


async def test_v2_checks_use_project_settings(monkeypatch, tmp_path):
    from agent_coder.scaffold import scaffold_project
    from agent_coder.shell_runner import ShellResult
    from agent_coder.tools import run_checks
    from agent_coder.tools.registry import ToolContext, ToolStatus

    scaffold_project("demo", workspace=tmp_path, git_init=False)
    base = tmp_path / "demo"
    (base / ".venv").mkdir()
    commands = []

    async def capture(command, **kwargs):
        commands.append(command)
        if "bandit" in command:
            return ShellResult(1, "", "No module named bandit")
        return ShellResult(0, "", "")

    monkeypatch.setattr(run_checks, "run_shell", capture)
    result = await run_checks._execute_result({}, ToolContext(workspace=str(base)))
    assert commands[-2].endswith("/mypy")
    assert commands[-1].endswith("-m bandit -q -r src")
    assert result.status == ToolStatus.ERROR
