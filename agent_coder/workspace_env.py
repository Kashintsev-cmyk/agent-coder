"""Workspace-local defaults and operator-controlled Codex network policy."""

import os
from pathlib import Path


def network_allowed(workspace: Path, write: bool) -> bool:
    """An exact canonical workspace must be explicitly enabled by the operator."""
    if not write:
        return False
    try:
        if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
            return False
    except (OSError, RuntimeError):
        return False
    allowed = os.environ.get("TELEGRAM_CODEX_NETWORK_WORKSPACES", "")
    return str(workspace) in {part.strip() for part in allowed.split(os.pathsep)}


def project_uv_env(workspace: Path) -> dict[str, str]:
    """Choose a local cache without following existing cache-directory symlinks."""
    if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
        raise ValueError("Noncanonical workspace")
    cache = workspace / ".cache" / "uv"
    for path in (cache.parent, cache):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("Unsafe workspace uv cache")
    return {"UV_CACHE_DIR": str(cache), "UV_LINK_MODE": "copy"}
