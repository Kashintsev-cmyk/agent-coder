"""Owner-confirmed clone grants, stored outside projects and bound to directory identity."""

import hashlib
import json
import os
import stat
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

from agent_coder.workspace_lock import directory_key, git_layout

MAX_GRANT = 4096


def _base(*, create: bool = False) -> Path:
    from agent_coder.config import config

    root = Path(config.SESSIONS_DIR)
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve(strict=True)
    base = root / "autonomy-grants"
    if create:
        base.mkdir(mode=0o700, exist_ok=True)
    info = base.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or base.resolve(strict=True) != base
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("Unsafe autonomy grant directory")
    return base


def _filename(path: Path) -> str:
    return hashlib.sha256(os.fsencode(path)).hexdigest() + ".json"


def _identity(path: Path) -> dict[str, str]:
    if path.resolve(strict=True) != path or git_layout(path) != (
        path / ".git",
        path / ".git",
    ):
        raise ValueError("Autonomy grant requires an independent canonical clone")
    return {
        "path": str(path),
        "directory": directory_key(path),
        "git": directory_key(path / ".git"),
    }


def granted(path: Path) -> bool:
    try:
        entry = _base() / _filename(path)
        fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > MAX_GRANT
            ):
                return False
            data = stream.read(MAX_GRANT + 1)
        if len(data) > MAX_GRANT:
            return False
        return json.loads(data) == _identity(path)
    except (OSError, RuntimeError, ValueError):
        return False


def grant_new_clone(path: Path) -> None:
    """Call only after the owner confirms isolate and its new clone is published."""
    value = _identity(path)
    base = _base(create=True)
    if base.is_relative_to(path) or path.is_relative_to(base):
        raise ValueError("Grant directory overlaps workspace")
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=base, encoding="utf-8", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, base / _filename(path))
    finally:
        if temporary is not None:
            with suppress(FileNotFoundError):
                temporary.unlink()


def revoke(path: Path) -> None:
    """Remove only the owner-issued grant; explicit deployment allowlist is separate."""
    with suppress(FileNotFoundError):
        (_base() / _filename(path)).unlink()
