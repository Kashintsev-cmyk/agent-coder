"""Project settings shared by scaffold and verification tools."""

import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

OPTIONS = {
    "kind": ("app", "telegram", "web", "cli", "library"),
    "purpose": ("personal", "commercial"),
    "stage": ("development", "testing", "production"),
    "database": ("none", "sqlite", "postgresql"),
    "deploy": ("none", "systemd", "docker"),
    "python": ("3.12", "3.13", "3.14", "3.11"),
}


@dataclass(frozen=True)
class ProjectProfile:
    kind: str = "app"
    purpose: str = "personal"
    stage: str = "development"
    database: str = "none"
    deploy: str = "none"
    python: str = "3.12"

    def __post_init__(self) -> None:
        for key, value in asdict(self).items():
            if value not in OPTIONS[key]:
                raise ValueError(f"{key}: {', '.join(OPTIONS[key])}")
        if self.kind == "library" and self.deploy != "none":
            raise ValueError("Для службы или контейнера нужна точка входа приложения")


def read_pyproject(base: Path) -> tuple[dict[str, Any] | None, str | None]:
    """(data, error). error заполнен, если файл есть, но не парсится."""
    p = base / "pyproject.toml"
    if not p.is_file():
        return None, None
    try:
        return tomllib.loads(p.read_text(encoding="utf-8")), None
    except (UnicodeError, tomllib.TOMLDecodeError) as e:
        return None, f"invalid TOML: {e}"
    except OSError as e:
        return None, f"unreadable: {e}"


def is_v2(data: dict[str, Any]) -> bool:
    tool = data.get("tool")
    profile = tool.get("agent-coder") if isinstance(tool, dict) else None
    return isinstance(profile, dict) and profile.get("standard") == 2
