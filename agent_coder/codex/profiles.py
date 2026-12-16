"""Operator-defined CODEX_HOME directories and first-use identity pins."""

import hashlib
import json
import os
import re
from pathlib import Path

from .transport import CodexError, Message


def homes(raw: str) -> dict[str, Path]:
    values = json.loads(raw)
    if not isinstance(values, dict):
        raise ValueError("Invalid profiles")
    values.setdefault("default", str(Path.home() / ".codex"))
    result: dict[str, Path] = {}
    for name, value in values.items():
        path = Path(value)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", name) or not path.is_absolute():
            raise ValueError("Invalid profile")
        if (
            path.resolve(strict=True) != path
            or not path.is_dir()
            or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o7777 != 0o700
        ):
            raise ValueError("Unsafe home")
        if any(
            path.is_relative_to(p) or p.is_relative_to(path) for p in result.values()
        ):
            raise ValueError("Overlapping homes")
        result[name] = path
    return result


def pin(path: Path, home: Path, response: Message) -> None:
    account = response["account"]
    user = response.get("userId") or account.get("email")
    if not user:
        raise CodexError("Missing account identity")
    identity = json.dumps([str(home), user, account.get("workspaceName")])
    digest = hashlib.sha256(identity.encode()).hexdigest()
    try:
        with path.open("x") as f:
            f.write(digest)
    except FileExistsError:
        if path.read_text() != digest:
            raise CodexError("Profile identity changed") from None
