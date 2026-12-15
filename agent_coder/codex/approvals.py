"""One-turn approvals. Native accept can bypass the sandbox, so restrict scope."""

import re
from pathlib import Path

from .transport import Message


def describe(request: Message, cwd: Path, changes: list[Message]) -> str | None:
    p = request["params"]
    if request["method"] == "item/commandExecution/requestApproval":
        command = p.get("command")
        if (
            p.get("kind", "command") != "command"
            or p.get("networkApprovalContext")
            or p.get("environmentId")
            or p.get("cwd") != str(cwd)
            or not isinstance(command, str)
        ):
            return None
        # These exact probes take no operands, redirections, substitutions or scripts.
        if not re.fullmatch(
            r"(?:/usr)?/bin/(?:pwd|ls(?: -[al]+)?|wc --version|uname(?: -[as])?)",
            command,
        ):
            return None
        return f"Команда (возможен выход из sandbox) · {command}"
    if (
        request["method"] != "item/fileChange/requestApproval"
        or p.get("grantRoot") is not None
        or not changes
    ):
        return None
    lines = []
    for change in changes:
        kind = change["kind"]
        if (
            kind.get("type") not in {"add", "delete", "update"}
            or set(kind) - {"type", "move_path"}
            or kind.get("move_path")
        ):
            return None
        path = cwd / change["path"]
        if (
            path.resolve() != path
            or not path.is_relative_to(cwd)
            or path == cwd
            or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1))
        ):
            return None
        rel = path.relative_to(cwd)
        if any(
            part.startswith(".") or not re.fullmatch(r"[a-zA-Z0-9._-]+", part)
            for part in rel.parts
        ):
            return None
        lines.append(f"{kind['type']} {rel}")
    text = "Изменение файлов\n" + "\n".join(lines)
    return text if len(text) < 2000 else None
