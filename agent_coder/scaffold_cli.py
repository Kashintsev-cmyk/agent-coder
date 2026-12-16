"""CLI adapter for scaffold and trusted bootstrap retry."""

import argparse
import json
import sys
from pathlib import Path

from agent_coder.scaffold import (
    OPTIONS,
    ProjectProfile,
    bootstrap_project,
    scaffold_project,
)
from agent_coder.standard.paths import bots_dir


def main() -> int:
    ap = argparse.ArgumentParser(prog="agent-coder-scaffold")
    ap.add_argument("--project", required=True)
    ap.add_argument(
        "--target", type=Path, help="Прямой дочерний каталог AGENT_CODER_BOTS_DIR"
    )
    ap.add_argument("--description", default="")
    ap.add_argument("--no-git", action="store_true")
    ap.add_argument("--json", action="store_true")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--bootstrap",
        action="store_true",
        help="Создать проект и установить зависимости",
    )
    mode.add_argument(
        "--bootstrap-only",
        action="store_true",
        help="Повторить установку и smoke-тест в доверенном проекте",
    )
    for key, choices in OPTIONS.items():
        ap.add_argument(
            "--" + key, choices=choices, default=getattr(ProjectProfile(), key)
        )
    args = ap.parse_args()
    target = args.target or bots_dir() / args.project
    error_code = 1
    try:
        if args.bootstrap_only:
            bootstrap_project(target)
            report = {"path": str(target), "bootstrap": "ready"}
        else:
            report = scaffold_project(
                args.project,
                target,
                description=args.description,
                git_init=not args.no_git,
                profile=ProjectProfile(**{key: vars(args)[key] for key in OPTIONS}),
                bootstrap=args.bootstrap,
            )
    except (ValueError, OSError, RuntimeError) as exc:
        error_code = 2 if isinstance(exc, ValueError) else 1
        report = {"error": str(exc), "path": str(target)}
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif "error" in report:
        print(f"ERROR: {report['error']} ({target})", file=sys.stderr)
    else:
        print(f"{report['path']} · bootstrap={report['bootstrap']}")
    return error_code if "error" in report else 0


if __name__ == "__main__":
    sys.exit(main())
