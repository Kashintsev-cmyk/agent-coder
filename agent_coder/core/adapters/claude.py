"""Claude Code CLI: `claude -p` with a stream-json output."""

from __future__ import annotations

import json
import re
import subprocess  # nosec B404
from pathlib import Path
from typing import Any

from agent_coder.core.adapters.base import (
    AGENT_RULES,
    Command,
    ModelInfo,
    RunRequest,
    cached_models,
    check_word,
)
from agent_coder.core.events import Event
from agent_coder.core.sandbox import agent_env

_PHASES = {
    "Read": "reading",
    "Glob": "reading",
    "Grep": "reading",
    "Edit": "editing",
    "Write": "editing",
    "NotebookEdit": "editing",
    "Bash": "running",
    "WebFetch": "searching",
    "WebSearch": "searching",
}
_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


class ClaudeAdapter:
    name = "claude"

    def command(self, request: RunRequest) -> Command:
        check_word(request.effort, "усилие")
        state_dir = Path.home().resolve() / ".agent-coder" / "claude"
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        argv = [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--strict-mcp-config",
            "--append-system-prompt",
            AGENT_RULES,
            # Nobody can answer prompts; the outer bwrap sandbox is the boundary.
            "--permission-mode",
            "bypassPermissions",
        ]
        for flag, value in (
            ("--resume", request.resume_id),
            ("--model", request.model),
            ("--effort", request.effort),
        ):
            if value:
                if value.startswith("-"):
                    raise ValueError(f"Недопустимое значение для {flag}")
                argv += [flag, value]
        env = agent_env(
            {"CLAUDE_CONFIG_DIR": str(state_dir), "DISABLE_AUTOUPDATER": "1"}
        )
        return Command(argv, request.prompt, env, state_dir)

    def models(self) -> list[ModelInfo]:
        return cached_models("claude", _load_models)

    def parse(self, line: str) -> list[Event]:
        try:
            raw = json.loads(line)
        except ValueError:
            return []
        if not isinstance(raw, dict):
            return []
        kind = raw.get("type")
        if kind == "system" and raw.get("subtype") == "init":
            return [Event("session", data=_pick(raw, "session_id", "model"))]
        if kind == "assistant":
            return _assistant(raw)
        if kind == "result":
            return _result(raw)
        return []


def _pick(raw: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: raw[key] for key in keys if raw.get(key) is not None}


def _assistant(raw: dict[str, Any]) -> list[Event]:
    # API failures arrive as synthetic replies; the result line reports them.
    if raw.get("error") or raw.get("is_api_error_message"):
        return []
    message = raw.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    events: list[Event] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "tool_use":
            name = str(block.get("name"))
            events.append(Event("activity", _PHASES.get(name, "working")))
        elif kind == "thinking":
            events.append(Event("activity", "thinking"))
        elif kind == "text" and not raw.get("parent_tool_use_id"):
            text = block.get("text")
            if isinstance(text, str) and text:
                events.append(Event("message", text))
    return events


def _result(raw: dict[str, Any]) -> list[Event]:
    events: list[Event] = []
    usage = raw.get("usage")
    if isinstance(usage, dict):
        data = _pick(usage, *_USAGE_KEYS)
        if raw.get("total_cost_usd") is not None:
            data["cost_usd"] = raw["total_cost_usd"]
        events.append(Event("usage", data=data))
    text = raw.get("result")
    text = text if isinstance(text, str) else ""
    session = _pick(raw, "session_id")
    # `subtype` is "success" even for a failed login; only `is_error` counts.
    if raw.get("is_error") is False:
        events.append(Event("done", text, session))
    else:
        errors = raw.get("errors")
        if not text and isinstance(errors, list):
            text = "; ".join(map(str, errors))
        text = text or str(raw.get("subtype") or "Неизвестная ошибка агента")
        events.append(Event("error", text, session | _pick(raw, "api_error")))
    return events


def parse_help(text: str) -> list[ModelInfo]:
    """Model aliases and effort levels as `claude --help` lists them."""
    flat = " ".join(text.split())
    efforts: tuple[str, ...] = ()
    found = re.search(r"--effort <level> [^(]*\(([a-z, ]+)\)", flat)
    if found:
        efforts = tuple(x.strip() for x in found.group(1).split(",") if x.strip())
    aliases: list[str] = []
    found = re.search(r"--model <model> .*?\(e\.g\. (.*?)\)", flat)
    if found:
        aliases = re.findall(r"'([a-z0-9.-]+)'", found.group(1))
    if aliases and "haiku" not in aliases:
        aliases.append("haiku")  # accepted by the CLI, absent from its examples
    return [ModelInfo(a, a.capitalize(), efforts) for a in aliases]


def _load_models() -> list[ModelInfo]:
    done = subprocess.run(  # nosec B603 B607
        ["claude", "--help"], capture_output=True, text=True, timeout=15, check=False
    )
    return parse_help(done.stdout)
