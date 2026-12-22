"""Workspace-local defaults and operator-controlled Codex network policy."""

import os
from pathlib import Path


def network_allowed(workspace: Path, write: bool) -> bool:
    """Enable networking in admitted write sessions unless explicitly restricted."""
    if not write:
        return False
    try:
        if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
            return False
    except (OSError, RuntimeError):
        return False
    allowed = os.environ.get("TELEGRAM_CODEX_NETWORK_WORKSPACES")
    if allowed is None:
        return True
    return str(workspace) in {part.strip() for part in allowed.split(os.pathsep)}


def project_write_roots(project_roots: list[Path]) -> set[Path]:
    configured = os.getenv("TELEGRAM_CODEX_WRITE_WORKSPACES", "")
    if not configured.strip():
        return {path.resolve() for path in project_roots}
    return {
        Path(part).resolve()
        for item in configured.split(os.pathsep)
        if (part := item.strip()) and Path(part).is_absolute()
    }


def project_uv_env(workspace: Path) -> dict[str, str]:
    """Choose a local cache without following existing cache-directory symlinks."""
    if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
        raise ValueError("Noncanonical workspace")
    cache = workspace / ".cache" / "uv"
    for path in (cache.parent, cache):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("Unsafe workspace uv cache")
    return {"UV_CACHE_DIR": str(cache), "UV_LINK_MODE": "copy"}


def project_temp_env(workspace: Path) -> dict[str, str]:
    """Local temporary files for a write-enabled Codex connection."""
    if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
        raise ValueError("Noncanonical workspace")
    work = workspace / ".codex-work"
    tmp = work / "tmp"
    for path in (work, tmp):
        path.mkdir(mode=0o700, exist_ok=True)
        if (
            path.is_symlink()
            or not path.is_dir()
            or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o077
        ):
            raise ValueError("Unsafe workspace temporary directory")
    # Ignore all local artifacts without editing the project's own .gitignore.
    ignore = work / ".gitignore"
    if not os.path.lexists(ignore):
        with ignore.open("x", encoding="utf-8") as stream:
            stream.write("*\n")
    return dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(tmp))


def sensitive_data_path(name: str) -> bool:
    """Obvious credential/data files, without rejecting source token tests."""
    for part in Path(name).parts:
        lower = part.lower()
        if lower == ".env.example":
            continue
        if (
            lower.startswith((".env", "id_rsa", "id_ed25519"))
            or lower
            in {
                ".git",
                ".ssh",
                ".aws",
                ".codex",
                ".codex-work",
                "auth.json",
                "credentials.json",
                "secrets.json",
                ".netrc",
                ".npmrc",
                ".pypirc",
                "secrets.toml",
            }
            or lower.endswith(
                (
                    ".pem",
                    ".key",
                    ".p12",
                    ".db",
                    ".sqlite",
                    ".sqlite3",
                    ".db-wal",
                    ".db-shm",
                    ".db-journal",
                    ".sqlite-wal",
                    ".sqlite-shm",
                    ".sqlite3-wal",
                    ".sqlite3-shm",
                )
            )
        ):
            return True
    return False
