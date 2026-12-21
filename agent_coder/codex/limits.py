"""Observed Codex limits, quota policy, cache and display."""

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from .transport import Message

WARNING_PERCENT = 20
CONFIRM_PERCENT = 10
CACHE_TTL = 60


class QuotaAction(StrEnum):
    ALLOW = "allow"
    WARN = "warn"
    CONFIRM = "confirm"
    BLOCK = "block"


@dataclass(frozen=True)
class QuotaWindow:
    limit_id: str
    slot: str
    remaining: int
    duration_minutes: int | None
    resets_at: int | None


@dataclass(frozen=True)
class QuotaSnapshot:
    observed_at: float
    windows: tuple[QuotaWindow, ...]


@dataclass(frozen=True)
class QuotaDecision:
    action: QuotaAction
    remaining: int | None
    reason: str


def parse_windows(data: dict) -> tuple[QuotaWindow, ...]:
    result: dict[tuple[str, str], QuotaWindow] = {}
    extra = data.get("rateLimitsByLimitId")
    snapshots = [
        ("codex", data.get("rateLimits")),
        *(extra.items() if isinstance(extra, dict) else []),
    ]

    for key, snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue

        limit_id = snapshot.get("limitId") or key
        if not isinstance(limit_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9._-]{1,60}", limit_id
        ):
            continue

        for slot in ("primary", "secondary"):
            item = snapshot.get(slot)
            if not isinstance(item, dict):
                continue

            used = item.get("usedPercent")
            if type(used) is not int or used < 0:
                continue

            duration = item.get("windowDurationMins")
            reset = item.get("resetsAt")

            window = QuotaWindow(
                limit_id=limit_id,
                slot=slot,
                remaining=max(0, 100 - used),
                duration_minutes=(
                    duration if type(duration) is int and duration > 0 else None
                ),
                resets_at=(
                    reset if type(reset) is int and 0 < reset < 253402290000 else None
                ),
            )

            identity = (limit_id, slot)
            previous = result.get(identity)
            if previous is None or window.remaining < previous.remaining:
                result[identity] = window

    return tuple(result.values())


class QuotaCache:
    def __init__(self) -> None:
        self._profiles: dict[str, dict[tuple[str, str], tuple[float, QuotaWindow]]] = {}

    def observe(
        self,
        profile: str,
        data: dict,
        *,
        now: float | None = None,
        partial: bool = False,
    ) -> QuotaSnapshot:
        current = time.monotonic() if now is None else now

        if not partial:
            self._profiles[profile] = {}

        entries = self._profiles.setdefault(profile, {})

        for window in parse_windows(data):
            key = (window.limit_id, window.slot)
            previous = entries.get(key)
            if previous is None or current >= previous[0]:
                entries[key] = (current, window)

        snapshot_time = max(
            current,
            max(
                (observed for observed, _ in entries.values()),
                default=current,
            ),
        )

        return self.get(profile, now=snapshot_time) or QuotaSnapshot(
            observed_at=current, windows=()
        )

    def get(
        self,
        profile: str,
        *,
        now: float | None = None,
    ) -> QuotaSnapshot | None:
        entries = self._profiles.get(profile)
        if not entries:
            return None

        current = time.monotonic() if now is None else now

        fresh = [
            (observed, window)
            for observed, window in entries.values()
            if 0 <= current - observed < CACHE_TTL
        ]

        if not fresh:
            return None

        return QuotaSnapshot(
            observed_at=min(observed for observed, _ in fresh),
            windows=tuple(window for _, window in fresh),
        )

    def invalidate(self, profile: str) -> None:
        self._profiles.pop(profile, None)

    def clear(self) -> None:
        self._profiles.clear()


def decide(
    snapshot: QuotaSnapshot | None,
    *,
    model_limit_ids: frozenset[str] = frozenset(),
    wall_time: float | None = None,
) -> QuotaDecision:
    applicable = {"codex"} | model_limit_ids
    current = time.time() if wall_time is None else wall_time

    windows = [
        window
        for window in (snapshot.windows if snapshot else ())
        if window.limit_id in applicable
        and (window.resets_at is None or window.resets_at > current)
    ]

    if not windows:
        return QuotaDecision(QuotaAction.WARN, None, "quota_unknown")

    remaining = min(window.remaining for window in windows)

    if remaining == 0:
        return QuotaDecision(QuotaAction.BLOCK, remaining, "quota_exhausted")

    if remaining <= CONFIRM_PERCENT:
        return QuotaDecision(QuotaAction.CONFIRM, remaining, "quota_critical")

    if remaining <= WARNING_PERCENT:
        return QuotaDecision(QuotaAction.WARN, remaining, "quota_low")

    observed = {(window.limit_id, window.slot) for window in windows}
    expected = {
        (limit_id, slot) for limit_id in applicable for slot in ("primary", "secondary")
    }

    if not expected.issubset(observed):
        return QuotaDecision(QuotaAction.WARN, remaining, "quota_partial")

    return QuotaDecision(QuotaAction.ALLOW, remaining, "quota_available")


def windows(data: Message) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}

    for window in parse_windows(data):
        length = window.duration_minutes
        period = f"{length} мин" if length is not None else "длительность неизвестна"
        reset = "недоступно"

        if window.resets_at is not None:
            reset = datetime.fromtimestamp(
                window.resets_at,
                timezone(timedelta(hours=3)),
            ).strftime("%d.%m %H:%M МСК")

        name = (
            "Лимит на 5 часов"
            if length == 300
            else "Недельный лимит"
            if length == 10080
            else f"{window.slot} ({period})"
        )

        key = f"{window.limit_id} · {name}"
        previous = result.get(key)

        if previous is None or window.remaining < previous[0]:
            result[key] = (window.remaining, reset)

    return result


def crossing(before: int, now: int) -> str:
    if now > before and (before == 0 or before <= 20 < now):
        return "Лимит восстановлен"
    if any(now <= level < before for level in (20, 10, 0)):
        return "Остаток лимита"
    return ""


def quota_message(decision: QuotaDecision) -> str:
    if decision.action == QuotaAction.BLOCK:
        return "Quota Guard: квота исчерпана. Запуск заблокирован."
    if decision.action == QuotaAction.CONFIRM:
        return "Quota Guard: запуск не подтверждён."
    if decision.remaining is None:
        return "Quota Guard: квота неизвестна. Запуск разрешён."
    if decision.reason == "quota_partial":
        return (
            f"Quota Guard: данные неполные, известный остаток "
            f"{decision.remaining}%. Запуск разрешён."
        )
    return f"Quota Guard: остаток {decision.remaining}%. Запуск разрешён."
