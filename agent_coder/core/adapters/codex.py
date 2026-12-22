"""Codex CLI: `codex exec --json`, one JSON event per line."""

from __future__ import annotations

import json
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
    "reasoning": "thinking",
    "command_execution": "running",
    "file_change": "editing",
    "web_search": "searching",
    "mcp_tool_call": "working",
}
_USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens")


class CodexAdapter:
    name = "codex"

    def command(self, request: RunRequest) -> Command:
        state_dir = Path.home().resolve() / ".agent-coder" / "codex"
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Codex has no flag for extra instructions: the core's rules go first.
        prompt = f"{AGENT_RULES}\n\n{request.prompt}"
        argv = ["codex", "exec", "-C", str(request.workspace)]
        if request.model:
            if request.model.startswith("-"):
                raise ValueError("Недопустимое значение для --model")
            argv += ["--model", request.model]
        if request.effort:
            check_word(request.effort, "усилие")
            argv += ["-c", f"model_reasoning_effort={request.effort}"]
        if request.verbosity:
            check_word(request.verbosity, "подробность")
            argv += ["-c", f"model_verbosity={request.verbosity}"]
        if request.resume_id:
            if request.resume_id.startswith("-"):
                raise ValueError("Недопустимое значение для resume")
            argv += ["resume"]
        argv += [
            "--json",
            # Nobody can answer prompts; the outer bwrap sandbox is the boundary.
            "--dangerously-bypass-approvals-and-sandbox",
        ]
        if request.resume_id:
            argv.append(request.resume_id)
        argv.append("-")  # prompt from stdin
        env = agent_env({"CODEX_HOME": str(state_dir)})
        return Command(argv, prompt, env, state_dir)

    def models(self) -> list[ModelInfo]:
        return cached_models("codex", _load_models)

    def parse(self, line: str) -> list[Event]:
        try:
            raw = json.loads(line)
        except ValueError:
            return []
        if not isinstance(raw, dict):
            return []
        kind = raw.get("type")
        found = raw.get("item")
        item: dict[str, Any] = found if isinstance(found, dict) else {}
        if kind == "thread.started" and isinstance(raw.get("thread_id"), str):
            return [Event("session", data={"session_id": raw["thread_id"]})]
        if kind == "item.started" and item.get("type") in _PHASES:
            return [Event("activity", _PHASES[item["type"]])]
        if kind == "item.completed" and item.get("type") == "agent_message":
            text = item.get("text")
            return [Event("message", text)] if isinstance(text, str) and text else []
        if kind == "turn.completed":
            usage = raw.get("usage")
            data = _pick(usage, *_USAGE_KEYS) if isinstance(usage, dict) else {}
            return [Event("usage", data=data), Event("done")]
        if kind == "turn.failed":
            error = raw.get("error")
            text = error.get("message") if isinstance(error, dict) else None
            return [Event("error", str(text or "Codex: задача не выполнена"))]
        if kind == "error":
            # Often transient (reconnecting); only turn.failed ends the task.
            return [Event("activity", "retrying")]
        return []


def _pick(raw: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: raw[key] for key in keys if raw.get(key) is not None}


def parse_catalog(text: str) -> list[ModelInfo]:
    """Visible models from `codex debug models`, with their own settings."""
    data = json.loads(text)
    items = data.get("models", []) if isinstance(data, dict) else data
    result = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str):
            continue
        levels = item.get("supported_reasoning_levels") or []
        efforts = tuple(
            str(x.get("effort") if isinstance(x, dict) else x) for x in levels
        )
        window = item.get("context_window")
        result.append(
            ModelInfo(
                slug,
                str(item.get("display_name") or slug),
                efforts,
                item.get("default_reasoning_level"),
                bool(item.get("support_verbosity")),
                item.get("default_verbosity"),
                window if isinstance(window, int) else None,
            )
        )
    return result


def _load_models() -> list[ModelInfo]:
    state_dir = Path.home().resolve() / ".agent-coder" / "codex"
    done = subprocess.run(  # nosec B603 B607
        ["codex", "debug", "models"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=agent_env({"CODEX_HOME": str(state_dir)}),
    )
    return parse_catalog(done.stdout)
