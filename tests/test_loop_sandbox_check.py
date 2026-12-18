"""agent_coder_check засчитывается как проверка изменённых файлов."""

from types import SimpleNamespace

from agent_coder.agent.loop import ToolStatus, _sandbox_check_passed


def _call(check: str) -> SimpleNamespace:
    return SimpleNamespace(name="agent_coder_check", arguments={"check": check})


def _ok() -> SimpleNamespace:
    return SimpleNamespace(
        status=ToolStatus.SUCCESS_NO_CHANGE, exit_code=0, changed_paths=()
    )


def test_pytest_and_ruff_count() -> None:
    assert _sandbox_check_passed(_call("pytest"), _ok())
    assert _sandbox_check_passed(_call("ruff"), _ok())


def test_preflight_failure_and_other_tools_do_not_count() -> None:
    assert not _sandbox_check_passed(_call("preflight"), _ok())
    failed = SimpleNamespace(status=ToolStatus.ERROR, exit_code=1, changed_paths=())
    assert not _sandbox_check_passed(_call("pytest"), failed)
    other = SimpleNamespace(name="read_file", arguments={"check": "pytest"})
    assert not _sandbox_check_passed(other, _ok())
