"""One external bubblewrap sandbox shared by every agent CLI.

The agent may write to the selected project and to its own state directory.
Everything else is read-only, credentials and env files (at any depth of the
project) are hidden, `.git` is read-only and the bot process is invisible. Network stays open: the CLI needs its model API,
so pushes are prevented by the absence of credentials, not by the network.
"""

from __future__ import annotations

import os
from pathlib import Path

BWRAP = Path("/usr/bin/bwrap")
RESOLV = Path("/etc/resolv.conf")

# Relative to HOME. Hidden entirely, whether they are files or directories.
HIDDEN = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".docker",
    ".kube",
    ".config/gh",
    ".config/git",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".agent-coder",
    ".claude",
    ".claude.json",
    ".codex",
)
_ENV_KEYS = ("LANG", "LC_ALL", "USER", "TERM")


class SandboxUnavailable(RuntimeError):
    """The task must not start without the sandbox."""


def agent_env(extra: dict[str, str]) -> dict[str, str]:
    """Allowlisted environment: bot tokens and provider keys never pass."""
    home = Path.home()
    env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    env.update(
        HOME=str(home),
        PATH=f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        TMPDIR="/tmp",  # nosec B108 - private tmpfs inside bwrap
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.update(extra)
    return env


def _is_env_file(name: str) -> bool:
    if name == ".env.example" or (
        name.startswith(".env.") and name.endswith(".example")
    ):
        return False
    return name in {".env", ".envrc"} or name.startswith(".env.")


def _env_files(root: Path, *, recursive: bool) -> tuple[list[Path], list[Path]]:
    """Return (env files, directories that cannot be inspected).

    Symlinked directories are not followed; a symlinked env file hides its
    target. An uninspectable directory must be hidden whole, never skipped.
    """
    found: set[Path] = set()
    closed: set[Path] = set()

    def unreadable(error: OSError) -> None:
        if error.filename and not isinstance(error, FileNotFoundError):
            closed.add(Path(error.filename))

    for current, dirs, files in os.walk(root, onerror=unreadable):
        if not recursive:
            dirs.clear()
        elif ".git" in dirs:
            dirs.remove(".git")
        for name in files:
            if _is_env_file(name):
                item = Path(current, name)
                try:
                    if item.is_file():
                        found.add(item.resolve())
                except OSError:
                    closed.add(Path(current))
    return sorted(found), sorted(closed)


def _hide(files: list[Path], directories: list[Path]) -> list[str]:
    result: list[str] = []
    for item in files:
        result += ["--ro-bind", "/dev/null", str(item)]
    for item in directories:
        result += ["--tmpfs", str(item)]
    return result


def sandbox_argv(workspace: Path, state_dir: Path, argv: list[str]) -> list[str]:
    """Wrap an agent command. Refuse instead of running unprotected."""
    home = Path.home().resolve()
    if not BWRAP.is_file():
        raise SandboxUnavailable("Нужен /usr/bin/bwrap: без песочницы задача не идёт")
    for path in (workspace, state_dir):
        if path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError("Нужен канонический каталог")
        if home.is_relative_to(path):
            raise ValueError("Каталог слишком широкий для песочницы")
    if workspace.is_relative_to(state_dir) or state_dir.is_relative_to(workspace):
        raise ValueError("Состояние агента должно лежать вне проекта")
    if any(workspace.is_relative_to(home / name) for name in HIDDEN):
        raise ValueError("Проект лежит в скрытом каталоге")

    result = [
        str(BWRAP),
        "--unshare-pid",
        "--unshare-ipc",
        "--die-with-parent",
        "--new-session",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",  # nosec B108 - private empty tmpfs inside bwrap
        "--tmpfs", "/run",
    ]  # fmt: skip
    resolv = RESOLV.resolve()
    if resolv.is_relative_to("/run") and resolv.is_file():
        result += ["--ro-bind", str(resolv), str(resolv)]
    for name in HIDDEN:
        path = home / name
        if path.is_dir():
            result += ["--tmpfs", str(path.resolve())]
        elif path.exists():
            result += ["--ro-bind", "/dev/null", str(path.resolve())]
    for sibling in sorted(workspace.parent.iterdir()):
        if sibling.is_dir() and sibling.resolve() != workspace:
            result += _hide(*_env_files(sibling, recursive=False))

    result += ["--bind", str(workspace), str(workspace)]
    git = workspace / ".git"
    if git.is_symlink():
        raise ValueError("Символическая ссылка вместо .git")
    if git.exists():
        result += ["--ro-bind", str(git), str(git)]
    result += _hide(*_env_files(workspace, recursive=True))
    result += ["--bind", str(state_dir), str(state_dir)]
    return [*result, "--chdir", str(workspace), "--", *argv]
