"""Тесты безопасности run_command: whitelist, pipe, секреты."""

from __future__ import annotations

import re

from agent_coder.tools.run_command import _is_safe_command, run_command_tool


def test_description_lists_read_only_whitelist():
    description = run_command_tool.description
    for command in (
        "ls",
        "cat",
        "head",
        "tail",
        "wc",
        "grep",
        "find",
        "git status",
        "git log",
        "git ls-files",
        "git diff",
        "git show",
    ):
        assert command in description
    hint = (
        "для истории используй git_log, для рабочего/staged diff — git_diff, "
        "для конкретной ревизии — git_show, не run_command"
    )
    assert hint in description


def test_description_examples_match_whitelist():
    description = run_command_tool.description
    assert re.search(r"\btop\b", description) is None
    for command in ("pgrep -x sshd", "netstat -tln", "ping -c 2 127.0.0.1"):
        assert _cmd(command), command


def _cmd(s: str) -> bool:
    return _is_safe_command({"command": s})


def test_env_blocked():
    assert _cmd("env") is False
    assert _cmd("printenv") is False
    assert _cmd("printenv ROUTERAI_API_KEY") is False


def test_env_in_pipe_blocked():
    assert _cmd("ps aux | env") is False
    assert _cmd("cat /etc/hostname | printenv") is False


def test_awk_safe_in_pipe_allowed():
    # B9.2g.6: безопасный awk в pipe разрешён (печать/фильтрация).
    assert _cmd("ps aux | awk '{print $2}'") is True


def test_awk_dangerous_in_pipe_blocked():
    assert _cmd("ps aux | awk '{system(\"reboot\")}'") is False
    assert _cmd("ps aux | awk '{print > \"/tmp/pwn\"}'") is False
    assert _cmd("ps aux | awk '{print >> \"/tmp/pwn\"}'") is False
    assert _cmd("ps aux | awk '{\"ls\" | getline x}'") is False
    assert _cmd("ps aux | awk -f /tmp/s.awk") is False


def test_sed_in_pipe_blocked():
    assert _cmd("ls | sed 's/x/cmd/e'") is False


def test_proc_self_environ_blocked():
    assert _cmd("cat /proc/self/environ") is False


def test_proc_thread_self_environ_blocked():
    assert _cmd("cat /proc/thread-self/environ") is False


def test_proc_pid_environ_blocked():
    assert _cmd("cat /proc/1234/environ") is False


def test_parens_blocked():
    assert _cmd("ls (foo)") is False


def test_braces_blocked():
    assert _cmd("cat {a,b}") is False


def test_safe_ls():
    assert _cmd("ls -la /home") is True


def test_safe_cat():
    assert _cmd("cat /etc/hostname") is True


def test_safe_pipe():
    assert _cmd("ps aux | head -20") is True
    assert _cmd("cat /proc/meminfo | grep Mem") is True


def test_safe_systemctl():
    assert _cmd("systemctl status agent-coder-bot --no-pager") is True


def test_rm_not_safe():
    assert _cmd("rm -rf /") is False


def test_semicolon_not_safe():
    assert _cmd("ls; rm -rf /") is False


def test_backtick_not_safe():
    assert _cmd("cat `whoami`") is False


# --- маскирование секретов ---


def test_mask_env_key():
    from agent_coder.log_safety import mask_secrets as _mask_secrets

    s = "ROUTERAI_API_KEY=sk-abcdef1234567890"
    out = _mask_secrets(s)
    assert "sk-abcdef" not in out
    assert "ROUTERAI_API_KEY=<hidden>" in out


def test_mask_telegram_token():
    from agent_coder.log_safety import mask_secrets as _mask_secrets

    s = "TELEGRAM_TOKEN=8779509898:AAF-DEADBEEF_short"
    out = _mask_secrets(s)
    assert "AAF-DEADBEEF" not in out


def test_mask_bearer():
    from agent_coder.log_safety import mask_secrets as _mask_secrets

    s = "Authorization: Bearer abc.def.ghi"
    out = _mask_secrets(s)
    assert "abc.def.ghi" not in out


def test_mask_sk_key_alone():
    from agent_coder.log_safety import mask_secrets as _mask_secrets

    s = "token is sk-abcdef1234567890XYZ"
    out = _mask_secrets(s)
    assert "sk-abcdef1234567890XYZ" not in out


def test_mask_keeps_normal_text():
    from agent_coder.log_safety import mask_secrets as _mask_secrets

    s = "total 42 files, size 1.2M"
    assert _mask_secrets(s) == s
