"""Validated model choices; no arbitrary configuration or permission overrides."""

import re
from dataclasses import dataclass

_ID = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_EFFORT = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def valid_model(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def valid_effort(value: object) -> bool:
    return isinstance(value, str) and _EFFORT.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class ModelSettings:
    model: str | None = None
    effort: str | None = None

    def __post_init__(self) -> None:
        if self.model is not None and not valid_model(self.model):
            raise ValueError("Invalid Codex model")
        if self.effort is not None and (
            self.model is None or not valid_effort(self.effort)
        ):
            raise ValueError("Invalid Codex reasoning effort")


@dataclass(frozen=True, slots=True)
class ModelChoice:
    model: str
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    is_default: bool = False


@dataclass(frozen=True, slots=True)
class Catalog:
    choices: tuple[ModelChoice, ...]
    live: bool

    def validate(self, settings: ModelSettings) -> None:
        if settings.model is None:
            return
        for choice in self.choices:
            if choice.model == settings.model:
                if settings.effort is not None and (
                    not self.live or settings.effort not in choice.efforts
                ):
                    raise ValueError("Reasoning is not confirmed for this model")
                return
        raise ValueError("Model is not in the available catalog")


def parse_choices(data: object) -> tuple[ModelChoice, ...]:
    if not isinstance(data, list) or len(data) > 200:
        raise ValueError("Invalid model list")
    result = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("Invalid model entry")
        if item.get("hidden") is True:
            continue
        name = item.get("model")
        if not isinstance(name, str) or not valid_model(name):
            continue
        raw = item.get("supportedReasoningEfforts")
        if not isinstance(raw, list) or len(raw) > 32:
            raise ValueError("Invalid reasoning catalog")
        efforts = tuple(
            dict.fromkeys(
                entry["reasoningEffort"]
                for entry in raw
                if isinstance(entry, dict)
                and valid_effort(entry.get("reasoningEffort"))
            )
        )
        default = item.get("defaultReasoningEffort")
        result.append(
            ModelChoice(
                name,
                efforts,
                default if default in efforts else None,
                item.get("isDefault") is True,
            )
        )
    return tuple(result)


def fallback_catalog(value: str) -> Catalog:
    names = dict.fromkeys(
        name for part in value.split(",") if valid_model(name := part.strip())
    )
    return Catalog(tuple(ModelChoice(name) for name in list(names)[:200]), False)
