"""Compact tool activity for conversational UIs (never contains tool output)."""

from agent_coder.llm.types import ToolCall
from agent_coder.log_safety import mask_secrets
from agent_coder.tools.registry import ToolStatus

_CHECKS = {"run_checks", "check_project_standard", "agent_coder_check"}
_WRITES = {"edit_file", "write_file"}
_READS = {
    "read_file",
    "read_files",
    "list_files",
    "search",
    "search_history",
    "git_status",
    "git_diff",
    "git_log",
    "git_show",
    "git_snapshot",
}


def tool_phase(call: ToolCall) -> str:
    if call.name in _READS:
        return "Читаю проект"
    if call.name in _WRITES:
        return "Вношу изменения"
    if call.name in _CHECKS:
        return "Запускаю проверки"
    if call.name == "run_command":
        return "Выполняю команду"
    return "Работаю"


def tool_detail(call: ToolCall, status: ToolStatus, exit_code: int | None) -> str:
    label = call.name
    if call.name in _CHECKS | {"run_command"}:
        key = "command" if call.name == "run_command" else "check"
        arg = call.arguments.get(key)
        if isinstance(arg, str) and arg:
            brief = " ".join(mask_secrets(arg).split())
            label += f": {brief[:300]}{'…' if len(brief) > 300 else ''}"
    if status == ToolStatus.REJECTED:
        result = "отклонено"
    elif status == ToolStatus.ERROR or exit_code not in (None, 0):
        result = "ошибка"
    else:
        result = "выполнено"
    if exit_code is not None:
        result += f", код {exit_code}"
    return f"{label} — {result}"
