#!/usr/bin/env python3
"""Manual probe: run the Claude adapter inside the sandbox and print events.

Log in once first:
    CLAUDE_CONFIG_DIR=~/.agent-coder/claude claude auth login
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_coder.core.adapters.base import RunRequest, read_events
from agent_coder.core.adapters.claude import ClaudeAdapter
from agent_coder.core.sandbox import sandbox_argv

WORKSPACE = Path("/home/botuser/bots/autonomy-sandbox")
PROMPT = "Перечисли функции в src/sandbox/calc.py одной фразой. Файлы не меняй."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt", nargs="?", default=PROMPT)
    parser.add_argument("--resume", help="session_id из прошлой пробы")
    parser.add_argument("--model")
    args = parser.parse_args()

    adapter = ClaudeAdapter()
    command = adapter.command(
        RunRequest(WORKSPACE, args.prompt, args.resume, args.model)
    )
    argv = sandbox_argv(WORKSPACE, command.state_dir, command.argv)
    ok = False
    with subprocess.Popen(
        argv,
        env=command.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as process:
        assert process.stdin and process.stdout
        process.stdin.write(command.stdin)
        process.stdin.close()
        for event in read_events(adapter, process.stdout):
            ok = ok or event.kind == "done"
            print(f"{event.kind:8} {event.text} {dict(event.data) or ''}", flush=True)
    print(f"exit code: {process.returncode}")
    return 0 if ok and process.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
